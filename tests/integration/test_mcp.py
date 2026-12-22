import asyncio
import re
from datetime import timedelta

import httpx
import pytest
from conftest import Chunks, json_response
from jsonschema import Draft202012Validator
from mcp import ClientSession, McpError, types
from mcp.shared.memory import (
    create_client_server_memory_streams,
    create_connected_server_and_client_session,
)

from symbolchain.CryptoTypes import PublicKey
from symbolchain.symbol.Network import Address, Network

from symbol_wallet import signer
from symbol_wallet import wallet as wallet_core
from symbol_wallet.policy import CONFIG_PATH, FACADE, Config
from symbol_wallet.server import create_server
from symbol_wallet.wallet import Wallet

pytestmark = pytest.mark.anyio


async def test_four_wallet_tools(wallet, chain, transit):
    async with create_connected_server_and_client_session(create_server(wallet)) as client:
        listed = (await client.list_tools()).tools
        tools = {tool.name: tool.inputSchema for tool in listed}
        assert set(tools) == {"get_wallet_info", "get_balance", "transfer", "get_transaction_status"}
        assert set(tools["transfer"]["properties"]) == {"recipient", "amount"}
        assert all(field["type"] == "string" for field in tools["transfer"]["properties"].values())
        description = next(tool.description for tool in listed if tool.name == "transfer")
        normalized = " ".join(description.lower().split())
        for phrase in (
            "moves funds",
            "never automatically retry",
            "unknown result",
            "timeout",
            "cancellation",
            "lost response",
            "may complete even after a client-side timeout",
            "get_transaction_status",
            "no hash",
            "manual verification",
        ):
            assert phrase in normalized
        info = await client.call_tool("get_wallet_info", {})
        assert info.structuredContent == wallet.get_wallet_info()
        balance = await client.call_tool("get_balance", {})
        assert balance.structuredContent == {"amount_atomic": "10001234", "amount_xym": "10.001234"}

        args = {"recipient": wallet.policy.allowed_recipients[0], "amount": "1.02"}
        for invalid in [dict(args, max_fee=99), dict(args, amount=1.02), dict(args, amount="11")]:
            denied = await client.call_tool("transfer", invalid)
            assert denied.isError
        assert transit.inputs == []

        sent = await client.call_tool("transfer", args)
        assert not sent.isError
        assert sent.structuredContent["status"] == "announced"
        tx_hash = sent.structuredContent["hash"]
        status = await client.call_tool("get_transaction_status", {"tx_hash": tx_hash})
        assert status.structuredContent == {"hash": tx_hash, "status": "finalized", "height": "50"}

        transit.override = "simulated-sensitive-data"
        error = await client.call_tool("transfer", args)
        assert error.isError
        assert "simulated-sensitive-data" not in str(error)
        assert len(chain.announced) == 1


async def test_mcp_balance_validation(wallet, chain, transit):
    async with create_connected_server_and_client_session(create_server(wallet)) as client:
        for mosaic_id in ("72c0212e67a08bce", "72c0212E67a08BCE"):
            chain.mosaics = [{"id": mosaic_id, "amount": "1000001"}]
            result = await client.call_tool("get_balance", {})
            assert not result.isError
            assert result.structuredContent == {"amount_atomic": "1000001", "amount_xym": "1.000001"}

        chain.mosaics = [{"id": "72C0212E67A08BCE", "amount": "18446744073709551615"}]
        maximum = await client.call_tool("get_balance", {})
        assert not maximum.isError
        assert maximum.structuredContent == {
            "amount_atomic": "18446744073709551615",
            "amount_xym": "18446744073709.551615",
        }

        chain.mosaics = [
            {"id": "72C0212E67A08BCE", "amount": "1000000"},
            {"id": "0000000000000001", "amount": "-1", "message": "private-marker"},
        ]
        error = await client.call_tool("get_balance", {})
        assert error.isError and error.structuredContent is None
        assert "Invalid REST integer" in error.content[0].text
        assert "private-marker" not in str(error)
        assert "amount_atomic" not in str(error) and "amount_xym" not in str(error)

    assert chain.requests.count(("GET", f"/accounts/{wallet.address}")) == 4
    assert transit.inputs == chain.announced == []


@pytest.mark.parametrize("tool", ["get_balance", "transfer"])
async def test_concurrent_mcp_tools(wallet, chain, transit, monkeypatch, tool):
    original = chain.transport.handler
    path = f"/accounts/{wallet.address}" if tool == "get_balance" else "/restrictions/account"
    entered, release = asyncio.Event(), asyncio.Event()

    async def respond(request):
        if request.url.path == path:
            entered.set()
            await release.wait()
        return original(request)

    monkeypatch.setattr(chain.transport, "handler", respond)
    args = (
        {}
        if tool == "get_balance"
        else {"recipient": wallet.policy.allowed_recipients[0], "amount": "1"}
    )
    async with create_connected_server_and_client_session(create_server(wallet)) as client:
        await client.list_tools()
        async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
            pending = tasks.create_task(client.call_tool(tool, args))
            await entered.wait()
            info = await client.call_tool("get_wallet_info", {})
            assert info.structuredContent == wallet.get_wallet_info()
            if tool == "transfer":
                balance = await client.call_tool("get_balance", {})
                assert balance.structuredContent == {
                    "amount_atomic": "10001234",
                    "amount_xym": "10.001234",
                }
            status = await client.call_tool("get_transaction_status", {"tx_hash": "D" * 64})
            assert status.structuredContent == {"hash": "D" * 64, "status": "not_found"}
            assert not pending.done()
            assert transit.inputs == chain.announced == []
            release.set()
        result = pending.result()
        assert not result.isError
        if tool == "transfer":
            assert result.structuredContent["status"] == "announced"
        else:
            assert result.structuredContent == {"amount_atomic": "10001234", "amount_xym": "10.001234"}
    assert len(transit.inputs) == len(chain.announced) == int(tool == "transfer")


@pytest.fixture
def held_restrictions(wallet, chain, monkeypatch):
    server = create_server(wallet)
    original = chain.transport.handler
    release = asyncio.Event()
    chunks = Chunks(release)
    request_ids = []

    async def respond(request):
        response = original(request)
        if request.url.path != "/restrictions/account" or release.is_set():
            return response
        request_ids.append(server.get_context().request_context.request_id)
        chunks.chunks = (release, await response.aread())
        return httpx.Response(200, stream=chunks)

    monkeypatch.setattr(chain.transport, "handler", respond)
    return server, chunks, release, request_ids


@pytest.mark.parametrize("action", ["timeout", "disconnect"])
async def test_mcp_stopped_transfer_does_not_resume(
    wallet, prepared, chain, transit, monkeypatch, action, held_restrictions
):
    before = prepared.read_bytes()
    server, chunks, release, _ = held_restrictions
    if action == "timeout":
        monkeypatch.setattr(wallet_core, "TOOL_TIMEOUT", 0.1)
    args = {"recipient": wallet.policy.allowed_recipients[0], "amount": "1"}
    async with asyncio.timeout(3):
        async with create_connected_server_and_client_session(server) as client:
            task = asyncio.create_task(client.call_tool("transfer", args))
            try:
                await chunks.entered.wait()
                if action == "timeout":
                    result = await task
                    assert result.isError and "Wallet operation unavailable" in result.content[0].text
                    info = await client.call_tool("get_wallet_info")
                    assert info.structuredContent == wallet.get_wallet_info()
            finally:
                if not task.done():
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
        assert chunks.closed and chunks.reads == 1
        release.set()
        await asyncio.sleep(0)
        assert transit.inputs == chain.announced == []
        assert prepared.read_bytes() == before


@pytest.mark.parametrize("action", ["client_timeout", "cancel", "eof"])
async def test_mcp_transfer_interruption(wallet, prepared, chain, transit, held_restrictions, action):
    """Characterize SDK 1.30.0. Recheck timeout behavior and README on SDK upgrades."""
    before = prepared.read_bytes()
    server, chunks, release, request_ids = held_restrictions
    args = {"recipient": wallet.policy.allowed_recipients[0], "amount": "1"}
    late_reply = asyncio.Event()

    async def on_message(message):
        # The SDK has discarded the response waiter for the expired request.
        if isinstance(message, RuntimeError) and "unknown request ID" in str(message):
            late_reply.set()

    async def call_transfer():
        timeout = timedelta(milliseconds=100) if action == "client_timeout" else None
        with pytest.raises(McpError) as error:
            await client.call_tool("transfer", args, read_timeout_seconds=timeout)
        return error.value.error

    async with asyncio.timeout(3), create_client_server_memory_streams() as (frontend, backend):
        # Run the same server as the SDK helper, but let EOF terminate it without cancelling its group.
        protocol = server._mcp_server
        async with (
            asyncio.TaskGroup() as tasks,
            ClientSession(*frontend, message_handler=on_message) as client,
        ):
            serving = tasks.create_task(protocol.run(*backend, protocol.create_initialization_options()))
            await client.initialize()
            pending = tasks.create_task(call_transfer())
            await chunks.entered.wait()
            if action == "eof":
                await frontend[1].aclose()
                await serving
                assert (await pending).code == types.CONNECTION_CLOSED
            elif action == "cancel":
                (request_id,) = request_ids
                params = types.CancelledNotificationParams(requestId=request_id)
                await client.send_notification(
                    types.ClientNotification(types.CancelledNotification(params=params))
                )
                assert (await pending).message == "Request cancelled"
            else:
                assert (await pending).code == httpx.codes.REQUEST_TIMEOUT
                assert not chunks.closed

            assert transit.inputs == chain.announced == []
            assert chunks.closed == (action != "client_timeout")
            release.set()
            if action == "client_timeout":
                await late_reply.wait()
            if action != "eof":
                info = await client.call_tool("get_wallet_info")
                assert info.structuredContent == wallet.get_wallet_info()
            assert chunks.closed and prepared.read_bytes() == before
            expected = int(action == "client_timeout")
            assert len(transit.inputs) == chain.requests.count(("PUT", "/transactions")) == expected
            assert len(chain.announced) == expected
            if action == "cancel":
                sent = await client.call_tool("transfer", args)
                assert sent.structuredContent["status"] == "announced"
                assert len(transit.inputs) == len(chain.announced) == 1


@pytest.mark.parametrize("tool", ["get_balance", "get_transaction_status"])
async def test_cumulative_read_tool_deadline(wallet, chain, transit, monkeypatch, tool):
    original = chain.transport.handler
    calls = []

    async def respond(request):
        calls.append(request.url.path)
        await asyncio.sleep(0.08)
        return original(request)

    args = {} if tool == "get_balance" else {"tx_hash": "D" * 64}
    async with create_connected_server_and_client_session(create_server(wallet)) as client:
        with monkeypatch.context() as patch:
            patch.setattr(chain.transport, "handler", respond)
            patch.setattr(wallet_core, "TOOL_TIMEOUT", 0.14)
            result = await client.call_tool(tool, args)
        assert result.isError and "Wallet operation unavailable" in result.content[0].text
        assert result.structuredContent is None
        assert all(
            value not in str(result) for value in ("10001234", "10.001234", "D" * 64, "not_found")
        )
        recovered = await client.call_tool(tool, args)
        assert recovered.structuredContent == (
            {"amount_atomic": "10001234", "amount_xym": "10.001234"}
            if tool == "get_balance"
            else {"hash": "D" * 64, "status": "not_found"}
        )
    assert calls == ["/node/info", "/network/properties"]
    assert transit.inputs == chain.announced == []


async def test_local_tool_masks_unexpected_error(wallet, monkeypatch):
    def fail():
        raise RuntimeError("private-marker")

    monkeypatch.setattr(wallet, "get_wallet_info", fail)
    async with create_connected_server_and_client_session(create_server(wallet)) as client:
        result = await client.call_tool("get_wallet_info", {})
    assert result.isError and "private-marker" not in str(result)
    assert "Wallet operation unavailable" in result.content[0].text


@pytest.fixture
async def listed_session(wallet, prepared):
    before = prepared.read_bytes()
    async with create_connected_server_and_client_session(create_server(wallet)) as client:
        listed = (await client.list_tools()).tools
        yield client, {tool.name: tool for tool in listed}
    assert prepared.read_bytes() == before


async def check_call(listed_session, name, args, valid, error=None):
    client, tools = listed_session
    validator = Draft202012Validator(tools[name].inputSchema)
    # Always exercise tools/call, even for inputs a schema-aware client would reject.
    result = await client.call_tool(name, args)
    assert validator.is_valid(args) is valid
    assert result.isError is (error is not None)
    if error:
        assert result.structuredContent is None
        assert error in result.content[0].text
        assert "private-marker" not in str(result)
    return result.structuredContent


async def test_public_input_contract(listed_session, chain, transit):
    client, tools = listed_session
    expected = {
        "get_wallet_info": set(),
        "get_balance": set(),
        "transfer": {"recipient", "amount"},
        "get_transaction_status": {"tx_hash"},
    }
    assert list(tools.values()) == (await client.list_tools()).tools
    assert tools.keys() == expected.keys()
    for name, fields in expected.items():
        tool = tools[name]
        schema = tool.inputSchema
        Draft202012Validator.check_schema(schema)
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert schema["properties"].keys() == set(schema.get("required", [])) == fields
        assert schema["title"] and tool.outputSchema and tool.description
        assert all(
            field["type"] == "string" and field["description"] and "enum" not in field
            for field in schema["properties"].values()
        )
        if not fields:
            assert Draft202012Validator(schema).is_valid({})
    transfer = tools["transfer"].inputSchema["properties"]
    hash_field = tools["get_transaction_status"].inputSchema["properties"]["tx_hash"]
    for field, low, high in [
        (transfer["amount"], 1, 21),
        (transfer["recipient"], 39, 39),
        (hash_field, 64, 64),
    ]:
        assert (field["minLength"], field["maxLength"]) == (low, high)
    assert "uint64" in transfer["amount"]["description"]
    assert "checksum" in transfer["recipient"]["description"]
    description = tools["get_transaction_status"].description.lower()
    for phrase in ("original 64-hex", "not_found", "does not prove", "confirmed", "only finalized"):
        assert phrase in description
    assert transit.inputs == chain.announced == []


@pytest.mark.parametrize(
    "amount,atomic",
    [
        ("0.000001", 1),
        ("1", 1_000_000),
        ("1.0", 1_000_000),
        ("1.20", 1_200_000),
        ("10.000000", 10_000_000),
    ],
)
async def test_valid_transfer_input(listed_session, wallet, chain, transit, amount, atomic):
    args = {"recipient": wallet.policy.allowed_recipients[0], "amount": amount}
    assert len(chain.requests) == 10
    result = await check_call(listed_session, "transfer", args, True)
    (tx,) = chain.announced
    assert len(chain.requests) == 14
    assert len(transit.inputs) == chain.requests.count(("PUT", "/transactions")) == 1
    assert tx.mosaics[0].amount.value == atomic
    assert str(Address(tx.recipient_address.bytes)) == args["recipient"]
    assert result == {"hash": str(FACADE.hash_transaction(tx)), "status": "announced"}


@pytest.mark.parametrize(
    "amount",
    [
        "0",
        "0.0",
        "0.000000",
        "-1",
        "+1",
        "1.1234567",
        "01",
        "1e2",
        "1.",
        ".1",
        " 1",
        "1 ",
        "1\n",
        "1\r\n",
        "１２",
        "NaN",
        "Infinity",
        "1" * 15,
        1.5,
        True,
        None,
        "",
        "private-marker",
    ],
)
async def test_invalid_amount(listed_session, wallet, chain, transit, amount):
    args = {"recipient": wallet.policy.allowed_recipients[0], "amount": amount}
    if not isinstance(amount, str):
        error = "Expected string arguments"
    elif amount in ("0", "0.0", "0.000000"):
        error = "Invalid amount"
    else:
        error = "Invalid XYM decimal"
    await check_call(listed_session, "transfer", args, False, error)
    assert transit.inputs == chain.announced == []
    assert ("PUT", "/transactions") not in chain.requests


@pytest.mark.parametrize(
    "case", ["short", "long", "lower", "hyphen", "mainnet", "base32", "alias", "newline"]
)
async def test_invalid_recipient(listed_session, wallet, chain, transit, case):
    recipient = wallet.policy.allowed_recipients[0]
    invalid = {
        "short": recipient[:-1],
        "long": recipient + "A",
        "lower": recipient.lower(),
        "hyphen": recipient[:6] + "-" + recipient[6:],
        "mainnet": str(Network.MAINNET.public_key_to_address(PublicKey(bytes(range(32))))),
        "base32": recipient[:5] + "0" + recipient[6:],
        "alias": "symbol.xym",
        "newline": recipient + "\n",
    }[case]
    await check_call(
        listed_session,
        "transfer",
        {"recipient": invalid, "amount": "1"},
        False,
        "Invalid Testnet address",
    )
    assert transit.inputs == chain.announced == []
    assert ("PUT", "/transactions") not in chain.requests


@pytest.mark.parametrize(
    "case,error",
    [
        ("limit", "Amount denied"),
        ("overflow", "Invalid amount"),
        ("checksum", "Invalid Testnet address"),
        ("allowlist", "Recipient denied"),
    ],
)
async def test_runtime_policy_after_schema(listed_session, wallet, chain, transit, case, error):
    recipient = wallet.policy.allowed_recipients[0]
    amount = "1"
    if case == "limit":
        amount = "10.000001"
    elif case == "overflow":
        amount = "18446744073709.551616"
    elif case == "checksum":
        raw = Address(recipient).bytes
        bad = Address(raw[:-1] + bytes([raw[-1] ^ 1]))
        assert not FACADE.network.is_valid_address(bad)
        recipient = str(bad)
    else:
        recipient = str(FACADE.network.public_key_to_address(PublicKey(bytes([1]) * 32)))
        assert FACADE.network.is_valid_address_string(recipient)
        assert recipient not in wallet.policy.allowed_recipients

    await check_call(listed_session, "transfer", {"recipient": recipient, "amount": amount}, True, error)
    assert transit.inputs == chain.announced == []
    assert ("PUT", "/transactions") not in chain.requests


@pytest.mark.parametrize(
    "tx_hash,valid",
    [
        ("A" * 64, True),
        ("a" * 64, True),
        ("aB09" * 16, True),
        ("D" * 63, False),
        ("D" * 65, False),
        ("G" * 64, False),
        ("0x" + "D" * 64, False),
        ("", False),
        ("D" * 64 + "\n", False),
        ("D" * 63 + " ", False),
    ],
)
async def test_hash_input(listed_session, chain, transit, tx_hash, valid):
    result = await check_call(
        listed_session,
        "get_transaction_status",
        {"tx_hash": tx_hash},
        valid,
        None if valid else "Invalid hash",
    )
    if valid:
        assert result == {"hash": tx_hash.upper(), "status": "not_found"}
        assert chain.requests[-1] == ("POST", "/transactionStatus")
        assert chain.status_queries[-1] == tx_hash.upper()
    assert transit.inputs == chain.announced == []
    assert ("PUT", "/transactions") not in chain.requests


@pytest.mark.parametrize("failure", [404, 500, "timeout"])
async def test_status_api_error(listed_session, transit, chain, monkeypatch, failure):
    client, _ = listed_session
    tx_hash = "A" * 64
    original = chain.transport.handler
    chain.requests.clear()
    chain.status_queries.clear()

    def respond(request):
        response = original(request)
        if request.url.path != "/transactionStatus":
            return response
        if failure == "timeout":
            raise httpx.ReadTimeout("private-marker")
        return json_response(
            failure,
            {
                "code": "ResourceNotFound",
                "message": "/transactionStatus does not exist",
                "detail": "private-marker",
            },
        )

    monkeypatch.setattr(chain.transport, "handler", respond)
    result = await client.call_tool("get_transaction_status", {"tx_hash": tx_hash})

    assert result.isError and result.structuredContent is None
    assert "Wallet operation unavailable" in result.content[0].text
    for text in (
        "private-marker",
        "ResourceNotFound",
        "does not exist",
        "not_found",
        "HTTPStatusError",
        "ReadTimeout",
    ):
        assert text not in str(result)
    assert chain.requests == [
        ("GET", "/node/info"),
        ("GET", "/network/properties"),
        ("GET", "/chain/info"),
        ("POST", "/transactionStatus"),
    ]
    assert chain.status_queries == [tx_hash]
    assert transit.inputs == chain.announced == []


async def test_unknown_status_recovery(listed_session, wallet, transit, chain):
    chain.timeout = True
    chain.requests.clear()
    chain.status_queries.clear()
    args = {"recipient": wallet.policy.allowed_recipients[0], "amount": "1"}
    sent = await check_call(listed_session, "transfer", args, True)
    (tx,) = chain.announced
    tx_hash = str(FACADE.hash_transaction(tx))
    assert sent == {"hash": tx_hash, "status": "unknown"}

    query = (listed_session, "get_transaction_status", {"tx_hash": tx_hash}, True)
    chain.status_codes[tx_hash] = 404
    await check_call(*query, error="Wallet operation unavailable")
    chain.status_codes.clear()
    chain.group = "not_found"
    assert await check_call(*query) == {"hash": tx_hash, "status": "not_found"}
    chain.group = "confirmed"
    assert await check_call(*query) == {"hash": tx_hash, "status": "finalized", "height": "50"}

    assert chain.status_queries == [tx_hash] * 3
    assert [r for r in chain.requests if r[1].startswith("/transactionStatus")] == [
        ("POST", "/transactionStatus")
    ] * 3
    assert transit.inputs == [FACADE.extract_signing_payload(tx)]
    assert chain.requests.count(("PUT", "/transactions")) == len(chain.announced) == 1


async def test_reject_extra_and_missing_arguments(listed_session, wallet, chain, transit):
    client, _ = listed_session
    args = {"recipient": wallet.policy.allowed_recipients[0], "amount": "1"}
    error = "Invalid wallet tool or arguments"
    for key in ("network", "mosaic_id", "max_fee", "deadline", "message", "payload", "key_version"):
        await check_call(listed_session, "transfer", {**args, key: "private-marker"}, False, error)
    for name, invalid in [
        ("get_wallet_info", {"extra": "private-marker"}),
        ("get_balance", {"extra": "private-marker"}),
        ("get_transaction_status", {"tx_hash": "D" * 64, "extra": "private-marker"}),
        ("transfer", {"amount": "1"}),
        ("transfer", {"recipient": args["recipient"]}),
        ("get_transaction_status", {}),
    ]:
        await check_call(listed_session, name, invalid, False, error)
    unknown = await client.call_tool("unknown_tool", {})
    assert unknown.isError and error in unknown.content[0].text
    assert transit.inputs == chain.announced == []
    assert ("PUT", "/transactions") not in chain.requests


async def test_dynamic_transfer_limit(config, prepared, chain, transit):
    servers = {}
    for limit, expected in [
        (10_000_000, "10.000000"),
        (11_000_000, "11.000000"),
        (1_234_567, "1.234567"),
        (1, "0.000001"),
        (1_000_000, "1.000000"),
        (2**64 - 1, "18446744073709.551615"),
    ]:
        data = config.model_dump(mode="json")
        data["policy"]["max_transfer_amount"] = limit
        wallet = await Wallet.create(Config.model_validate(data), transit.signer, chain.node, prepared)
        servers[expected] = create_server(wallet)

    for expected, server in servers.items():
        async with create_connected_server_and_client_session(server) as client:
            listed = await client.list_tools()
        text = listed.model_dump_json()
        for private in (
            *config.policy.allowed_recipients,
            config.vault.key_name,
            signer.VAULT_URL,
            str(CONFIG_PATH),
            "vault",
            "allowed_recipients",
            "max_fee",
            "runtime.token",
        ):
            assert private.lower() not in text.lower()
        description = next(tool.description for tool in listed.tools if tool.name == "transfer")
        assert re.findall(r"Maximum ([0-9]+\.[0-9]{6}) XYM per transfer", description) == [expected]
        for phrase in (
            "Minimum 0.000001 XYM",
            "6 fractional digits",
            "permitted Testnet address",
            "Announced means accepted for processing",
            "Only finalized indicates finality",
            "Unknown means",
            "Never automatically retry",
            "client-side timeout",
            "manual verification",
        ):
            assert phrase in description
    assert transit.inputs == chain.announced == []
    assert ("PUT", "/transactions") not in chain.requests

"""Run only in the disposable Linux test image, never against host configuration."""

import asyncio
import json
import os
import sys
from contextlib import nullcontext
from pathlib import Path

import httpx
import pytest
from conftest import json_response, mock_chain, seed_setup
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from scripts.setup_wallet import save_state
from symbol_wallet import server
from symbol_wallet.policy import CONFIG_PATH, Config
from symbol_wallet.wallet import STATE_PATH, identity, load_state


async def run_server():
    config = Config.load()
    metadata = json.loads(os.environ["TEST_PUBLIC_METADATA"])

    async def record(request):
        with (Path.home() / "requests").open("a") as log:
            print(request.method, request.url.path, file=log)

    def vault(request):
        if request.method == "GET" and request.url.path == "/transit/keys/symbol-agent":
            return json_response(200, {"data": metadata})
        return httpx.Response(403)

    async with mock_chain(config, json.loads(os.environ["TEST_TRANSACTIONS"])) as chain:
        chain.rules = config.policy.expected()
        chain.node.client.event_hooks["request"].append(record)
        server.node_client = lambda url: nullcontext(chain.node.client)
        server.runtime_vault = lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(vault),
            base_url="http://vault.invalid",
            event_hooks={"request": [record]},
        )
        await server.async_main()


async def request(config, metadata, transactions):
    params = StdioServerParameters(
        command=sys.executable,
        args=[__file__],
        env={
            "TEST_PUBLIC_METADATA": json.dumps(metadata),
            "TEST_TRANSACTIONS": json.dumps(transactions),
            "PYTHONPATH": "/app:/app/src",
        },
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        denied = await session.call_tool(
            "transfer", {"recipient": config.policy.allowed_recipients[0], "amount": "10.000001"}
        )
        assert denied.isError and "Amount denied" in denied.content[0].text


@pytest.mark.anyio
async def test_h1(config, transit, chain):
    assert os.geteuid() == 10001 and Path.home() == Path("/home/wallet")
    assert CONFIG_PATH == Path("/etc/symbol-wallet-mcp/config.yaml")
    assert STATE_PATH == Path("/home/wallet/.config/symbol-wallet-mcp/wallet-state.json")
    assert Config.load() == config
    original = CONFIG_PATH.read_bytes()
    raised = original.replace(b"10000000", b"11000000")
    assert raised != original
    key = await transit.signer.public_key()
    state = {"identity": identity(config, key), "hashes": []}
    STATE_PATH.parent.mkdir(mode=0o700, parents=True)
    save_state(STATE_PATH, state)
    state["hashes"] = seed_setup(chain, config, transit.key)
    save_state(STATE_PATH, state)
    assert load_state(STATE_PATH, config, key) == state
    await request(config, transit.metadata, chain.transactions)

    with pytest.raises(PermissionError):
        CONFIG_PATH.write_bytes(raised)
    with pytest.raises(PermissionError):
        CONFIG_PATH.chmod(0o666)
    with pytest.raises(PermissionError):
        CONFIG_PATH.unlink()
    replacement = Path.home() / "config.yaml"
    replacement.write_bytes(raised)
    with pytest.raises(PermissionError):
        replacement.replace(CONFIG_PATH)

    assert CONFIG_PATH.read_bytes() == original
    assert Config.load().policy.max_transfer_amount == 10_000_000
    await request(config, transit.metadata, chain.transactions)
    calls = (Path.home() / "requests").read_text().splitlines()
    assert calls.count("GET /transit/keys/symbol-agent") == 2
    assert calls.count("POST /restrictions/account") == 2
    assert calls.count("POST /transactionStatus") == 6
    allowed_posts = {"POST /restrictions/account", "POST /transactionStatus"}
    assert all(call.startswith("GET ") or call in allowed_posts for call in calls)


if __name__ == "__main__":
    asyncio.run(run_server())

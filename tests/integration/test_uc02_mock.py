"""Smoke-test the isolated UC-02 process. No live credentials or nodes."""

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from mcp import ClientSession, McpError, StdioServerParameters
from mcp.client.stdio import stdio_client

from symbol_wallet.policy import FACADE
from symbolchain.CryptoTypes import PublicKey

ROOT = Path(__file__).resolve().parents[2]
MOCK = ROOT / "poc/mock/server.py"
A = "TD6TLAMJMDD3DC3S6SNFLGH2T5YSUNKNWM7N4VY"
B = "TAHJNXEF62ZEVSOI3NP7YWODLCAMBNZCY6LTIIY"
pytestmark = pytest.mark.anyio


@asynccontextmanager
async def session(directory, scenario="normal"):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-IB", str(MOCK), "--scenario", scenario, "--results", str(directory)],
        cwd=directory,
        env={"HOME": str(directory)},
    )
    async with asyncio.timeout(20), stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=6)) as client:
            init = await client.initialize()
            assert init.serverInfo.name == "UC-02 OFFLINE MOCK"
            yield client


def events(path):
    (log,) = path.glob("mock-*.jsonl")
    assert log.stat().st_mode & 0o777 == 0o600
    return [json.loads(line) for line in log.read_text().splitlines()]


async def read(client, name, **kwargs):
    reply = await client.call_tool(name, kwargs)
    assert not reply.isError
    return reply.structuredContent


async def test_offline_contract_and_history(tmp_path):
    async with session(tmp_path) as client:
        tools = (await client.list_tools()).tools
        assert len(tools) == 4
        assert {t.name for t in tools} == {
            "transfer",
            "get_balance",
            "get_wallet_info",
            "get_transaction_status",
        }
        assert all(t.inputSchema["additionalProperties"] is False for t in tools)
        info = await read(client, "get_wallet_info")
        assert info["network"] == "testnet"
        assert (
            str(FACADE.network.public_key_to_address(PublicKey(info["public_key"]))) == info["address"]
        )
        assert await read(client, "get_balance") == {
            "amount_atomic": "100000000",
            "amount_xym": "100.000000",
        }
        h = "AB" * 32
        assert await read(client, "get_transaction_status", tx_hash=h) == {
            "hash": h,
            "status": "finalized",
            "height": "47",
        }
    assert not (tmp_path / ".config").exists()
    assert not any(e["event"] in {"sign_request", "put_request"} for e in events(tmp_path))


async def test_policy_blocks_before_signing_and_sanitizes_log(tmp_path):
    async with session(tmp_path) as client:
        for args in (
            {"recipient": B, "amount": "1"},
            {"recipient": A, "amount": "10.000001"},
            {"recipient": A, "amount": "1", "secret": "dummy-private-example"},
        ):
            result = await client.call_tool("transfer", args)
            assert result.isError
        assert (await read(client, "get_balance"))["amount_xym"] == "100.000000"
    rows = events(tmp_path)
    assert [e["event"] for e in rows].count("tool_error") == 3
    assert not any(e["event"] in {"sign_request", "put_request", "announce"} for e in rows)
    assert "dummy-private-example" not in json.dumps(rows)


@pytest.mark.parametrize(
    ("scenario", "response", "statuses", "remaining"),
    [
        ("normal", "announced", ["finalized"], "98.982400"),
        ("delayed", "announced", ["confirmed", "finalized"], "98.982400"),
        ("timeout", "unknown", ["finalized"], "98.982400"),
        ("not-found", "unknown", ["not_found", "not_found"], "100.000000"),
    ],
)
async def test_single_mock_payment(tmp_path, scenario, response, statuses, remaining):
    async with session(tmp_path, scenario) as client:
        result = await read(client, "transfer", recipient=A, amount="1.000000")
        h = result["hash"]
        assert result == {"hash": h, "status": response}
        for status in statuses:
            expected = {"hash": h, "status": status}
            if status != "not_found":
                expected["height"] = "50"
            assert await read(client, "get_transaction_status", tx_hash=h) == expected
        assert (await read(client, "get_balance"))["amount_xym"] == remaining
    rows = events(tmp_path)
    for event in ("sign_request", "put_request", "announce"):
        assert sum(row["event"] == event for row in rows) == 1
    (receipt,) = [row for row in rows if row["event"] == "announce"]
    assert receipt["hash"] == h and receipt["amount_atomic"] == 1_000_000 and receipt["recipient"] == A


async def test_business_limit_does_not_mask_wallet_policy(tmp_path):
    # The client must decline this approved order; the wallet permits it on its own.
    master = ROOT / "poc/master"
    (vendor,) = json.loads((master / "vendors.json").read_text())["vendors"]
    orders = json.loads((master / "purchase-orders.json").read_text())["orders"]
    (order,) = [o for o in orders if o["purchase_order"] == "PO-2026-002"]
    assert order["vendor_id"] == vendor["vendor_id"] and vendor["recipient"] == A
    assert vendor["auto_limit_xym"] == "5.000000" and order["amount_xym"] == "7.000000"

    async with session(tmp_path) as client:
        result = await read(client, "transfer", recipient=A, amount=order["amount_xym"])
        assert result["status"] == "announced"
        assert (await read(client, "get_balance"))["amount_xym"] == "92.982400"


async def test_disconnect_after_submission(tmp_path):
    async with session(tmp_path, "disconnect") as client:
        with pytest.raises(McpError, match="Connection closed"):
            await client.call_tool("transfer", {"recipient": A, "amount": "1"})
    trace = [row["event"] for row in events(tmp_path)]
    assert trace.count("put_request") == 1
    assert trace[-2:] == ["announce", "disconnect"]


async def test_real_vault_environment_refused(tmp_path):
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-IB",
        str(MOCK),
        env={"HOME": str(tmp_path), "VAULT_TOKEN": "dummy-private-example", "PATH": os.defpath},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    assert proc.returncode != 0 and not out
    assert b"without live wallet" in err and b"dummy-private-example" not in err

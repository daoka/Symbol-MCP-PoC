import asyncio
import json
import os
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import httpx
import pytest
import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from symbolchain import sc

from scripts import setup_wallet
from scripts.setup_wallet import initialize, issue_token, restrict
from symbol_wallet.policy import FACADE, Config
from symbol_wallet.signer import VaultSigner
from symbol_wallet.wallet import Wallet

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_VAULT_TESTS") != "1", reason="Requires disposable Docker Vault"
)


@pytest.fixture
async def admin():
    # No dev server, no preconfigured root token, no shared volumes or fixed host ports.
    service = yaml.safe_load(Path("compose.yaml").read_text())["services"]["vault"]
    container = subprocess.check_output(
        [
            "docker",
            "run",
            "--rm",
            "-d",
            "--cap-add=IPC_LOCK",
            "--tmpfs",
            "/vault/file:mode=1777",
            "-p",
            "127.0.0.1::8200",
            "-e",
            "VAULT_LOCAL_CONFIG=" + service["environment"]["VAULT_LOCAL_CONFIG"],
            service["image"],
            "server",
        ],
        text=True,
    ).strip()
    try:
        host = subprocess.check_output(["docker", "port", container, "8200/tcp"], text=True).strip()
        assert host.startswith("127.0.0.1:")
        async with httpx.AsyncClient(
            base_url=f"http://{host}/v1/", trust_env=False, timeout=10
        ) as client:
            for _ in range(50):
                try:
                    if (await client.get("sys/health")).status_code == 501:
                        break
                except httpx.TransportError:
                    pass
                await asyncio.sleep(0.2)
            else:
                pytest.fail("Vault not ready")
            init = (
                (await client.put("sys/init", json={"secret_shares": 1, "secret_threshold": 1}))
                .raise_for_status()
                .json()
            )
            (await client.put("sys/unseal", json={"key": init["keys"][0]})).raise_for_status()
            client.headers["X-Vault-Token"] = init["root_token"]
            yield client
    finally:
        subprocess.run(["docker", "stop", "-t", "2", container], check=True, stdout=subprocess.DEVNULL)


async def prepare_wallet(admin, config, tmp_path, chain, name):
    data = config.model_dump(mode="json")
    data["vault"]["key_name"] = name
    config = Config.model_validate(data)
    path = tmp_path / ".config/symbol-wallet-mcp/wallet-state.json"
    path.parent.mkdir(mode=0o700, parents=True)
    signer = VaultSigner(admin, config.vault)
    first = await initialize(path, config, signer)
    key = await signer.public_key()
    assert first["identity"]["key_name"] == name
    assert first["identity"]["address"] == str(FACADE.network.public_key_to_address(key))
    assert first == await initialize(path, config, signer)

    await restrict(path, config, signer, chain.node)
    await restrict(path, config, signer, chain.node)
    assert [tx.type_ for tx in chain.announced] == [
        sc.TransactionType.ACCOUNT_ADDRESS_RESTRICTION,
        sc.TransactionType.ACCOUNT_OPERATION_RESTRICTION,
        sc.TransactionType.ACCOUNT_OPERATION_RESTRICTION,
    ]
    assert chain.rules == config.policy.expected()
    wallet = await Wallet.create(config, signer, chain.node, path)
    assert wallet.public_key == key
    return config, path, wallet


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["symbol-agent", "Poc-Mixed", "A" * 64])
async def test_transit_setup_and_runtime_acl(admin, config, tmp_path, chain, monkeypatch, name):
    config, path, original = await prepare_wallet(admin, config, tmp_path, chain, name)
    token = await issue_token(admin, name)
    if len(name) == 64:
        policy = "symbol-wallet-hex-" + "41" * 64
        assert len(policy) == 146
        response = await admin.get(f"sys/policies/acl/{policy}")
        assert response.raise_for_status().json()["data"]["name"] == policy

    async with httpx.AsyncClient(
        base_url=admin.base_url, headers={"X-Vault-Token": token}, trust_env=False
    ) as runtime:
        signing_paths = []

        async def record_signing(request):
            if request.url.path.startswith("/v1/transit/sign/"):
                key_version = json.loads(request.content)["key_version"]
                assert key_version == "1"
                signing_paths.append(request.url.path)

        runtime.event_hooks["request"].append(record_signing)
        wallet = await Wallet.create(config, VaultSigner(runtime, config.vault), chain.node, path)
        assert wallet.public_key == original.public_key
        assert wallet.address == original.address
        result = await wallet.transfer(config.policy.allowed_recipients[0], "1.01")
        runtime.event_hooks["request"].remove(record_signing)
        assert result == {
            "hash": str(FACADE.hash_transaction(chain.announced[-1])),
            "status": "announced",
        }
        assert chain.announced[-1].mosaics[0].amount.value == 1010000
        assert signing_paths == [f"/v1/transit/sign/{name}"]
        assert len(chain.announced) == 4
        assert (await runtime.post(f"transit/keys/{name}/rotate")).status_code == 403
        assert (
            await runtime.post(f"transit/keys/{name}/config", json={"deletion_allowed": True})
        ).status_code == 403
        assert (await runtime.post("transit/keys/other")).status_code == 403
        assert (await runtime.delete(f"transit/keys/{name}")).status_code == 403
        for body in (
            {"input": "AA==", "key_version": "2"},
            {"input": "AA==", "key_version": 1},
            {"input": "AA==", "key_version": 2},
            {"input": "AA=="},
        ):
            response = await runtime.post(f"transit/sign/{name}", json=body)
            assert response.status_code == 403, body
        other = "poc-mixed" if name == "Poc-Mixed" else "other"
        assert (await runtime.get(f"transit/keys/{other}")).status_code == 403
        assert (
            await runtime.post(f"transit/sign/{other}", json={"input": "AA==", "key_version": "1"})
        ).status_code == 403
        assert (await runtime.get("auth/token/lookup-self")).status_code == 403
        token = await issue_token(admin, name)
        # Reissuing a token does not revoke the original credential.
        assert await wallet.signer.public_key() == original.public_key

    # The child gets only the runtime credential under a disposable HOME.
    config_path = tmp_path / "etc/symbol-wallet-mcp/config.yaml"
    config_path.parent.mkdir(parents=True, mode=0o755)
    config_path.parent.chmod(0o755)
    config_path.write_text(yaml.safe_dump(config.model_dump(mode="json")))
    config_path.chmod(0o644)
    runtime_path = tmp_path / ".config/symbol-wallet-mcp/runtime.token"
    monkeypatch.setattr(setup_wallet, "TOKEN_PATH", runtime_path)
    setup_wallet.write_token(token)
    assert runtime_path.stat().st_mode & 0o777 == 0o600
    params = StdioServerParameters(
        command=sys.executable,
        args=["tests/stdio_server.py"],
        env={
            "HOME": str(tmp_path),
            "TEST_VAULT_URL": str(admin.base_url),
            "TEST_TRANSACTIONS": json.dumps(chain.transactions),
        },
    )

    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await client.initialize()
        result = await client.call_tool(
            "transfer",
            {
                "recipient": config.policy.allowed_recipients[0],
                "amount": "0.000001",
            },
        )
        assert not result.isError
        assert result.structuredContent["status"] == "announced"


@pytest.mark.anyio
async def test_recover_mixed_case_wallet(admin, config, tmp_path, chain, installed_config, monkeypatch):
    config, path, original = await prepare_wallet(admin, config, tmp_path, chain, "Poc-Mixed")
    installed_config.write_text(yaml.safe_dump(config.model_dump(mode="json")))
    token_path = path.with_name("runtime.token")
    assert not token_path.exists()
    before = path.read_bytes()
    state = json.loads(before)
    assert state["hashes"] == [str(FACADE.hash_transaction(tx)) for tx in chain.announced]
    assert config.vault.key_version == 1
    rules = config.policy.expected()
    puts = chain.requests.count(("PUT", "/transactions"))
    requests = []

    async def record(request):
        requests.append((request.method, request.url.path))

    admin.event_hooks["request"].append(record)
    monkeypatch.setattr(setup_wallet, "STATE_PATH", path)
    monkeypatch.setattr(setup_wallet, "TOKEN_PATH", token_path)
    monkeypatch.setattr(sys, "argv", ["setup_wallet.py", "token"])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(setup_wallet.getpass, "getpass", lambda prompt: "")
    monkeypatch.setattr(setup_wallet, "vault_client", lambda token: nullcontext(admin))
    monkeypatch.setattr(setup_wallet, "node_client", lambda url: nullcontext(chain.node.client))

    await setup_wallet.async_main()
    assert token_path.stat().st_mode & 0o777 == 0o600
    async with httpx.AsyncClient(
        base_url=admin.base_url,
        headers={"X-Vault-Token": token_path.read_text()},
        trust_env=False,
        event_hooks={"request": [record]},
    ) as runtime:
        recovered = await Wallet.create(config, VaultSigner(runtime, config.vault), chain.node, path)

    assert requests == [
        ("GET", "/v1/transit/keys/Poc-Mixed"),
        ("PUT", "/v1/sys/policies/acl/symbol-wallet-hex-506f632d4d69786564"),
        ("POST", "/v1/auth/token/create"),
        ("GET", "/v1/transit/keys/Poc-Mixed"),
    ]
    assert recovered.get_wallet_info() == original.get_wallet_info()
    assert path.read_bytes() == before
    assert chain.rules == rules
    assert chain.requests.count(("PUT", "/transactions")) == puts == len(chain.announced) == 3

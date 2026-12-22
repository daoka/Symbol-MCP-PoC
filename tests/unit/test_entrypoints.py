import fcntl
import json
import os
import stat
import sys
from contextlib import nullcontext
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import yaml
from conftest import Chunks, config_owners, json_response, seed_transfer, status_hash

from scripts import setup_wallet
from symbol_wallet import server, signer
from symbol_wallet.policy import FACADE, Config, Rejected
from symbol_wallet.wallet import identity

pytestmark = pytest.mark.anyio


@pytest.fixture
def isolated(tmp_path, monkeypatch, installed_config):
    state = tmp_path / "home/.config/symbol-wallet-mcp/wallet-state.json"
    monkeypatch.setattr(server, "STATE_PATH", state)
    monkeypatch.setattr(setup_wallet, "STATE_PATH", state)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    return state


@pytest.fixture
def no_prompt_or_network(monkeypatch):
    calls = Mock()
    monkeypatch.setattr(server, "runtime_vault", calls.runtime_vault)
    monkeypatch.setattr(server, "node_client", calls.node_client)
    monkeypatch.setattr(server, "create_server", calls.create_server)
    monkeypatch.setattr(setup_wallet.getpass, "getpass", calls.prompt)
    monkeypatch.setattr(setup_wallet, "vault_client", calls.vault_client)
    monkeypatch.setattr(setup_wallet, "node_client", calls.node_client)
    yield
    assert calls.mock_calls == []


@pytest.fixture
def no_external_calls(isolated, no_prompt_or_network):
    yield
    assert not isolated.parent.exists()


@pytest.mark.parametrize("variable", ["WALLET_CONFIG", "VAULT_TOKEN"])
async def test_forbidden_environment_stops_server(
    variable, monkeypatch, installed_config, no_external_calls
):
    alternative = installed_config.with_name("private-marker")
    alternative.write_text(installed_config.read_text().replace("10000000", "11000000"))
    monkeypatch.setenv(variable, str(alternative))
    with pytest.raises(SystemExit) as error:
        await server.async_main()
    assert "private-marker" not in str(error.value)


async def test_cli_rejects_config_option(monkeypatch, no_external_calls):
    monkeypatch.setattr(sys, "argv", ["setup_wallet.py", "init", "--config", "other.yaml"])
    with pytest.raises(SystemExit) as error:
        await setup_wallet.async_main()
    assert error.value.code == 2


@pytest.mark.parametrize(
    "entry", ["mcp", "init", "restrict", "token"], ids=["H1-22", "H1-23", "H1-24", "H1-25"]
)
async def test_bad_config_stops_before_any_external_call(
    entry, installed_config, monkeypatch, no_external_calls, capsys
):
    installed_config.write_text("private-marker: [")
    if entry == "mcp":
        with pytest.raises(SystemExit, match="Cannot read or validate") as error:
            await server.async_main()
    else:
        monkeypatch.setattr(sys, "argv", ["setup_wallet.py", entry, "--send-testnet"])
        with pytest.raises(Rejected, match="Cannot read or validate") as error:
            await setup_wallet.async_main()
    assert "private-marker" not in str(error.value)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("entry", ["mcp", "init", "restrict", "token"])
async def test_ambiguous_limit_stops_before_io(
    entry,
    installed_config,
    isolated,
    prepared,
    monkeypatch,
    no_prompt_or_network,
    transit,
    chain,
    capsys,
):
    isolated.parent.mkdir(parents=True, mode=0o700)
    prepared.rename(isolated)
    before = isolated.read_bytes()
    token = isolated.with_name("runtime.token")
    token.write_bytes(b"existing test file")
    monkeypatch.setattr(setup_wallet, "TOKEN_PATH", token)
    monkeypatch.setattr(signer, "TOKEN_PATH", token)
    assert Config.load().policy.max_transfer_amount == 10_000_000
    text = installed_config.read_text()
    assert text.count("max_transfer_amount: 10000000\n") == 1
    installed_config.write_text(
        text.replace("max_transfer_amount: 10000000", "max_transfer_amount: 010000000")
    )
    if entry != "mcp":
        monkeypatch.setattr(sys, "argv", ["setup_wallet.py", entry, "--send-testnet"])

    with pytest.raises(
        SystemExit if entry == "mcp" else Rejected, match="^Invalid configuration integer$"
    ):
        if entry == "mcp":
            await server.async_main()
        else:
            await setup_wallet.async_main()

    assert isolated.read_bytes() == before and token.read_bytes() == b"existing test file"
    assert transit.inputs == chain.announced == chain.requests == []
    assert capsys.readouterr() == ("", "")


async def test_startup_uses_fixed_config_and_keeps_policy(
    installed_config, isolated, prepared, tmp_path, transit, chain, monkeypatch
):
    isolated.parent.mkdir(parents=True, mode=0o700)
    prepared.rename(isolated)
    monkeypatch.chdir(tmp_path)
    raised = installed_config.read_text().replace("10000000", "11000000")
    (tmp_path / "config.yaml").write_text(raised)
    monkeypatch.setattr(server, "runtime_vault", lambda: nullcontext(transit.signer.client))
    monkeypatch.setattr(server, "node_client", lambda url: nullcontext(chain.node.client))
    started = Mock()
    started.return_value.run_stdio_async = AsyncMock()
    monkeypatch.setattr(server, "create_server", started)

    await server.async_main()
    started.return_value.run_stdio_async.assert_awaited_once_with()
    (wallet,) = started.call_args.args
    assert wallet.policy.max_transfer_amount == 10_000_000
    installed_config.write_text(raised)

    with pytest.raises(Rejected, match="Amount denied"):
        await wallet.transfer(wallet.policy.allowed_recipients[0], "10.000001")
    assert not transit.inputs
    assert not chain.announced


@pytest.fixture
def cli_lock(isolated, monkeypatch):
    lock = isolated.with_suffix(".json.lock")
    descriptors = []
    real_open = os.open

    def track_open(path, flags, *args, **kwargs):
        if os.path.basename(path) == lock.name:
            assert flags & os.O_NONBLOCK  # never hang the suite on a FIFO
        fd = real_open(path, flags, *args, **kwargs)
        if path == isolated.parent or os.path.basename(path) == lock.name:
            descriptors.append(fd)
        return fd

    monkeypatch.setattr(sys, "argv", ["setup_wallet.py", "init"])
    monkeypatch.setattr(os, "open", track_open)
    yield lock
    for fd in descriptors:
        with pytest.raises(OSError):
            os.fstat(fd)


async def test_cli_initializes_private_state_once(
    isolated, installed_config, monkeypatch, config, transit, chain, cli_lock
):
    installed_config.parent.chmod(0o555)
    created = []

    def respond(request):
        if request.url.path == "/sys/mounts":
            return json_response(200, {"data": {"transit/": {"type": "transit"}}})
        assert request.url.path == "/transit/keys/symbol-agent"
        if request.method == "POST":
            created.append(request.url.path)
            return httpx.Response(204)
        if not created:
            return httpx.Response(404)
        return json_response(200, {"data": transit.metadata})

    def prompt(message):
        with cli_lock.open("a") as other, pytest.raises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return ""

    monkeypatch.setattr(setup_wallet.getpass, "getpass", prompt)
    monkeypatch.setattr(
        setup_wallet,
        "vault_client",
        lambda token: httpx.AsyncClient(
            base_url="http://vault.invalid", transport=httpx.MockTransport(respond)
        ),
    )
    monkeypatch.setattr(setup_wallet, "node_client", lambda url: nullcontext(chain.node.client))

    try:
        await setup_wallet.async_main()
        await setup_wallet.async_main()
    finally:
        installed_config.parent.chmod(0o755)

    assert list(installed_config.parent.iterdir()) == [installed_config]
    assert stat.S_IMODE(isolated.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(isolated.stat().st_mode) == 0o600
    assert stat.S_IMODE(cli_lock.stat().st_mode) == 0o600
    assert json.loads(isolated.read_text()) == {
        "identity": identity(config, await transit.signer.public_key()),
        "hashes": [],
    }
    assert created == ["/transit/keys/symbol-agent"]


@pytest.mark.parametrize(
    "kind", [0o755, 0o777, "owner", "symlink", "file"], ids=["F03", "F04", "F05", "F06", "F07"]
)
async def test_reject_unsafe_state_directory(isolated, cli_lock, no_prompt_or_network, kind):
    directory = isolated.parent
    directory.parent.mkdir(parents=True)
    if kind == "file":
        directory.write_bytes(b"existing file")
    else:
        if kind == "symlink":
            target = directory.with_name("target")
            target.mkdir(mode=0o700)
            directory.symlink_to(target)
        else:
            directory.mkdir(mode=0o700)
        isolated.write_bytes(b"existing state")
        if isinstance(kind, int):
            directory.chmod(kind)
    before = directory.lstat()
    uid = os.geteuid()
    owners = (
        config_owners(isolated, directory_uid=uid + 1, file_uid=uid)
        if kind == "owner"
        else nullcontext()
    )

    with owners, pytest.raises(Rejected):
        await setup_wallet.async_main()

    assert directory.lstat() == before
    assert not cli_lock.exists()
    if kind == "file":
        assert directory.read_bytes() == b"existing file"
    else:
        assert isolated.read_bytes() == b"existing state"


@pytest.mark.parametrize(
    "kind",
    [0o644, 0o666, "owner", "symlink", "fifo", "directory"],
    ids=["F10", "F11", "F12", "F13", "F14", "F15"],
)
async def test_reject_unsafe_lock(isolated, cli_lock, no_prompt_or_network, kind):
    isolated.parent.mkdir(mode=0o700, parents=True)
    isolated.write_bytes(b"existing state")
    isolated.chmod(0o600)
    if kind == "symlink":
        cli_lock.symlink_to(isolated)
    elif kind == "fifo":
        os.mkfifo(cli_lock, 0o600)
    elif kind == "directory":
        cli_lock.mkdir(mode=0o700)
    else:
        cli_lock.write_bytes(b"existing lock")
        cli_lock.chmod(0o600 if kind == "owner" else kind)
    before = cli_lock.lstat()
    uid = os.geteuid()
    owners = (
        config_owners(cli_lock, directory_uid=uid, file_uid=uid + 1)
        if kind == "owner"
        else nullcontext()
    )

    with owners, pytest.raises(Rejected):
        await setup_wallet.async_main()

    assert cli_lock.lstat() == before
    assert isolated.read_bytes() == b"existing state"
    if stat.S_ISREG(before.st_mode):
        assert cli_lock.read_bytes() == b"existing lock"


async def test_cli_rejects_fifo_even_when_open_succeeds(isolated, cli_lock, no_prompt_or_network):
    isolated.parent.mkdir(mode=0o700, parents=True)
    os.mkfifo(cli_lock, 0o600)
    # A waiting reader lets the nonblocking writer open the FIFO and reach fstat.
    with os.fdopen(os.open(cli_lock, os.O_RDONLY | os.O_NONBLOCK), "rb"):
        with pytest.raises(Rejected, match="Unsafe wallet lock file"):
            await setup_wallet.async_main()
    assert cli_lock.is_fifo()
    assert not isolated.exists()


async def test_cli_does_not_wait_for_held_lock(isolated, cli_lock, no_prompt_or_network, monkeypatch):
    isolated.parent.mkdir(mode=0o700, parents=True)
    cli_lock.write_bytes(b"")
    cli_lock.chmod(0o600)
    real_flock = fcntl.flock

    def nonblocking_flock(fd, operation):
        assert operation == fcntl.LOCK_EX | fcntl.LOCK_NB
        real_flock(fd, operation)

    with cli_lock.open("a") as other:
        real_flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        monkeypatch.setattr(fcntl, "flock", nonblocking_flock)
        with pytest.raises(Rejected):
            await setup_wallet.async_main()
    assert not isolated.exists()


async def test_cli_can_restart_after_interrupted_prompt(
    isolated, cli_lock, prepared, monkeypatch, transit, chain
):
    isolated.parent.mkdir(mode=0o700, parents=True)
    prepared.rename(isolated)
    prompt = Mock(side_effect=[EOFError, ""])
    monkeypatch.setattr(setup_wallet.getpass, "getpass", prompt)
    monkeypatch.setattr(setup_wallet, "vault_client", lambda token: nullcontext(transit.signer.client))
    monkeypatch.setattr(setup_wallet, "node_client", lambda url: nullcontext(chain.node.client))

    with pytest.raises(EOFError):
        await setup_wallet.async_main()
    inode = cli_lock.stat().st_ino
    await setup_wallet.async_main()

    assert cli_lock.stat().st_ino == inode
    assert prompt.call_count == 2


@pytest.fixture(
    params=[
        "unrelated_history",
        "version",
        "chain",
        "status",
        "status404",
        "status500",
        "oversize",
        "duplicate",
        "restrictions",
    ]
)
def invalid_startup(request, isolated, prepared, config, chain, transit, monkeypatch):
    isolated.parent.mkdir(parents=True, mode=0o700)
    state = json.loads(prepared.read_bytes())
    assert chain.rules == config.policy.expected()
    if request.param == "unrelated_history":
        state["hashes"][2] = seed_transfer(chain, config, transit.key, 50)
        last_request = ("GET", f"/transactions/confirmed/{state['hashes'][2]}")
        message = "Unexpected setup transaction"
    elif request.param in ("oversize", "duplicate"):
        original = chain.transport.handler

        def respond(req):
            response = original(req)
            if req.url.path != "/chain/info":
                return response
            if request.param == "oversize":
                return httpx.Response(200, headers={"content-length": "9999999"}, stream=Chunks(b"{}"))
            return httpx.Response(200, stream=Chunks(b'{"height":"1","height":"2"}'))

        monkeypatch.setattr(chain.transport, "handler", respond)
        last_request = ("GET", "/chain/info")
        message = "Response too large" if request.param == "oversize" else "Duplicate JSON key"
    elif request.param == "version":
        chain.restriction_version = 999
        last_request = ("POST", "/restrictions/account")
        message = "Invalid restrictions response"
    elif request.param == "restrictions":
        chain.rules.clear()
        last_request = ("POST", "/restrictions/account")
        message = "Account restrictions mismatch"
    elif request.param == "chain":
        chain.http_statuses["/chain/info"] = 206
        last_request = ("GET", "/chain/info")
        message = "Unexpected REST status"
    else:
        code = {"status": 206, "status404": 404, "status500": 500}[request.param]
        chain.status_codes[state["hashes"][0]] = code
        last_request = ("POST", "/transactionStatus")
        message = "Unexpected REST status" if code == 206 else code
    setup_wallet.save_state(isolated, state)
    before = isolated.read_bytes()
    yield message
    assert isolated.read_bytes() == before
    assert chain.requests[-1] == last_request
    assert chain.requests.count(last_request) == 1
    if request.param.startswith("status"):
        assert chain.status_queries == state["hashes"][:1]
    assert transit.inputs == chain.announced == []


async def test_invalid_history_blocks_mcp(invalid_startup, transit, chain, monkeypatch):
    create_server = Mock()
    monkeypatch.setattr(server, "runtime_vault", lambda: nullcontext(transit.signer.client))
    monkeypatch.setattr(server, "node_client", lambda url: nullcontext(chain.node.client))
    monkeypatch.setattr(server, "create_server", create_server)

    message = "Startup failed" if isinstance(invalid_startup, int) else invalid_startup
    with pytest.raises(SystemExit, match=message):
        await server.async_main()
    create_server.assert_not_called()


@pytest.fixture
def token_cli(isolated, chain, monkeypatch):
    path = isolated.with_name("runtime.token")
    monkeypatch.setattr(setup_wallet, "TOKEN_PATH", path)
    monkeypatch.setattr(sys, "argv", ["setup_wallet.py", "token"])
    monkeypatch.setattr(setup_wallet.getpass, "getpass", lambda prompt: "")
    monkeypatch.setattr(setup_wallet, "node_client", lambda url: nullcontext(chain.node.client))
    return path


async def test_invalid_history_blocks_acl_and_token(invalid_startup, token_cli, transit, monkeypatch):
    token_cli.write_bytes(b"existing test file")
    before = token_cli.read_bytes()
    requests = []

    async def record(r):
        requests.append((r.method, r.url.path))

    transit.signer.client.event_hooks["request"].append(record)
    monkeypatch.setattr(setup_wallet, "vault_client", lambda token: nullcontext(transit.signer.client))
    issue, write = Mock(), Mock()
    monkeypatch.setattr(setup_wallet, "issue_token", issue)
    monkeypatch.setattr(setup_wallet, "write_token", write)

    if isinstance(invalid_startup, int):
        with pytest.raises(httpx.HTTPStatusError) as error:
            await setup_wallet.async_main()
        assert error.value.response.status_code == invalid_startup
    else:
        with pytest.raises(Rejected, match=invalid_startup):
            await setup_wallet.async_main()

    assert requests == [("GET", "/transit/keys/symbol-agent")]
    issue.assert_not_called()
    write.assert_not_called()
    assert token_cli.read_bytes() == before


@pytest.mark.parametrize("failure", [404, 500, "timeout"])
async def test_status_interruption_and_resume(
    token_cli, isolated, config, transit, chain, monkeypatch, failure
):
    isolated.parent.mkdir(parents=True, mode=0o700)
    account = identity(config, await transit.signer.public_key())
    setup_wallet.save_state(isolated, {"identity": account, "hashes": []})
    monkeypatch.setattr(sys, "argv", ["setup_wallet.py", "restrict", "--send-testnet"])
    monkeypatch.setattr(setup_wallet, "vault_client", lambda token: nullcontext(transit.signer.client))
    original = chain.transport.handler
    at_put = []

    def respond(request):
        if request.method == "PUT":
            at_put.append(json.loads(isolated.read_bytes())["hashes"])
        if request.url.path == "/transactionStatus" and not chain.status_queries:
            if failure == "timeout":
                original(request)
                raise httpx.ReadTimeout("offline")
            chain.status_codes[status_hash(request)] = failure
        return original(request)

    monkeypatch.setattr(chain.transport, "handler", respond)
    with pytest.raises(httpx.ReadTimeout if failure == "timeout" else httpx.HTTPStatusError) as error:
        await setup_wallet.async_main()

    if failure != "timeout":
        assert error.value.response.status_code == failure
    (first,) = json.loads(isolated.read_bytes())["hashes"]
    assert first == str(FACADE.hash_transaction(chain.announced[0]))
    assert at_put == [[first]] and chain.status_queries == [first]
    assert len(transit.inputs) == len(chain.announced) == 1
    assert chain.rules == config.policy.expected(1)

    chain.status_codes.clear()
    await setup_wallet.async_main()

    hashes = json.loads(isolated.read_bytes())["hashes"]
    assert hashes[0] == first and len(set(hashes)) == 3
    assert hashes == [str(FACADE.hash_transaction(tx)) for tx in chain.announced]
    assert at_put == [hashes[:1], hashes[:2], hashes]
    assert chain.status_queries == [first, *hashes]
    assert chain.rules == config.policy.expected()
    wallet = await setup_wallet.Wallet.create(config, transit.signer, chain.node, isolated)
    assert wallet.address == account["address"]
    assert len(transit.inputs) == len(chain.announced) == 3


@pytest.fixture
def token_requests(token_cli, isolated, prepared, config, installed_config, transit, chain, monkeypatch):
    isolated.parent.mkdir(parents=True, mode=0o700)

    def prepare(name, policies, failure=None):
        data = config.model_dump(mode="json")
        data["vault"]["key_name"] = name
        installed_config.write_text(yaml.safe_dump(data))
        state = json.loads(prepared.read_bytes())
        state["identity"]["key_name"] = name
        setup_wallet.save_state(isolated, state)
        requests = []

        def respond(request):
            requests.append(request)
            if request.method == "GET":
                return json_response(200, {"data": transit.metadata})
            assert chain.restriction_queries == [state["identity"]["address"]]
            if request.method == "PUT":
                return httpx.Response(500 if failure == "acl" else 204)
            if failure == "token":
                return httpx.Response(500)
            return json_response(200, {"auth": {"policies": policies, "client_token": "private-marker"}})

        monkeypatch.setattr(
            setup_wallet,
            "vault_client",
            lambda token: httpx.AsyncClient(
                base_url="http://vault.invalid/v1/", transport=httpx.MockTransport(respond)
            ),
        )
        return requests

    return prepare


@pytest.mark.parametrize(
    "name,policy",
    [
        ("symbol-agent", "symbol-wallet-runtime-symbol-agent"),
        ("poc-mixed", "symbol-wallet-runtime-poc-mixed"),
        ("Poc-Mixed", "symbol-wallet-hex-506f632d4d69786564"),
        ("POC-MIXED", "symbol-wallet-hex-504f432d4d49584544"),
        ("123_-", "symbol-wallet-runtime-123_-"),
        ("A", "symbol-wallet-hex-41"),
        ("a", "symbol-wallet-runtime-a"),
        ("A" * 64, "symbol-wallet-hex-" + "41" * 64),
        ("hex-41", "symbol-wallet-runtime-hex-41"),
    ],
)
async def test_token_after_valid_history(
    token_cli, token_requests, isolated, transit, chain, name, policy
):
    requests = token_requests(name, [policy])
    before = isolated.read_bytes()
    for _ in range(2):
        requests.clear()
        chain.restriction_queries.clear()
        await setup_wallet.async_main()

        assert [(r.method, str(r.url)) for r in requests] == [
            ("GET", f"http://vault.invalid/v1/transit/keys/{name}"),
            ("PUT", f"http://vault.invalid/v1/sys/policies/acl/{policy}"),
            ("POST", "http://vault.invalid/v1/auth/token/create"),
        ]
        acl = json.loads(requests[1].content)["policy"]
        expected = f"""
            path "transit/keys/{name}" {{ capabilities = ["read"] }}
            path "transit/sign/{name}" {{
                capabilities = ["update"]
                required_parameters = ["key_version", "input"]
                allowed_parameters = {{ "key_version" = ["1"] "input" = [] }}
            }}
        """
        assert acl.split() == expected.split()
        assert json.loads(requests[2].content) == {
            "policies": [policy],
            "no_default_policy": True,
            "ttl": "1h",
            "renewable": False,
        }
        assert token_cli.read_bytes() == b"private-marker"
        assert token_cli.stat().st_mode & 0o777 == 0o600
        assert isolated.read_bytes() == before
        assert transit.inputs == chain.announced == []
        assert ("PUT", "/transactions") not in chain.requests


@pytest.mark.parametrize("failure", ["wrong", "case", "extra", "empty", "acl", "token"])
async def test_token_failure_preserves_files(
    token_cli, token_requests, isolated, chain, transit, capsys, failure
):
    policy = "symbol-wallet-hex-506f632d4d69786564"
    policies = {
        "wrong": ["symbol-wallet-runtime-poc-mixed"],
        "case": [policy.upper()],
        "extra": [policy, "unexpected-extra-policy"],
        "empty": [],
    }
    requests = token_requests("Poc-Mixed", policies.get(failure, [policy]), failure)
    token_cli.write_bytes(b"existing test file")
    token_cli.chmod(0o600)
    before = isolated.read_bytes()

    if failure in policies:
        with pytest.raises(Rejected, match="^Unexpected token privileges$") as error:
            await setup_wallet.async_main()
    else:
        with pytest.raises(httpx.HTTPStatusError, match="500") as error:
            await setup_wallet.async_main()

    expected = [
        ("GET", "/v1/transit/keys/Poc-Mixed"),
        ("PUT", f"/v1/sys/policies/acl/{policy}"),
    ]
    if failure != "acl":
        expected.append(("POST", "/v1/auth/token/create"))
    assert [(r.method, r.url.path) for r in requests] == expected
    assert token_cli.read_bytes() == b"existing test file"
    assert token_cli.stat().st_mode & 0o777 == 0o600
    assert isolated.read_bytes() == before
    assert transit.inputs == chain.announced == []
    assert ("PUT", "/transactions") not in chain.requests
    captured = capsys.readouterr()
    assert "private-marker" not in captured.out + captured.err + str(error.value)


async def test_server_closes_clients_on_stdio_exit(isolated, prepared, chain, transit, monkeypatch):
    isolated.parent.mkdir(parents=True, mode=0o700)
    prepared.rename(isolated)
    token_path = isolated.with_name("runtime.token")
    token_path.write_text("test-only")
    token_path.chmod(0o600)
    monkeypatch.setattr(signer, "TOKEN_PATH", token_path)

    def respond(request):
        if request.url.path == "/auth/token/lookup-self":
            return httpx.Response(403)
        return transit.transport.handler(request)

    vault = httpx.AsyncClient(base_url="http://vault.invalid", transport=httpx.MockTransport(respond))
    node = httpx.AsyncClient(
        base_url="https://test.invalid", transport=httpx.MockTransport(chain.transport.handler)
    )
    monkeypatch.setattr(signer, "vault_client", lambda token: vault)
    monkeypatch.setattr(server, "node_client", lambda url: node)
    run = AsyncMock()
    monkeypatch.setattr(server.WalletServer, "run_stdio_async", run)
    await server.async_main()

    run.assert_awaited_once_with()
    assert vault.is_closed and node.is_closed
    assert len(chain.requests) == 10


async def test_duplicate_vault_admin_json_stops_initialization(isolated, config):
    chunks = Chunks(b'{"data":{},"data":{"transit/":{"type":"transit"}}}')
    calls = []

    def respond(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, stream=chunks)

    async with httpx.AsyncClient(
        base_url="http://vault.invalid", transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(Rejected, match="Duplicate JSON key"):
            await setup_wallet.initialize(isolated, config, signer.VaultSigner(client, config.vault))
    assert calls == [("GET", "/sys/mounts")]
    assert chunks.closed and not isolated.exists()

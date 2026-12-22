import asyncio
from functools import partial
from types import SimpleNamespace

import httpx
import pytest
from conftest import Chunks

from symbol_wallet import http_io, rest, signer
from symbol_wallet.http_io import read_json, stream
from symbol_wallet.policy import Rejected
from symbol_wallet.rest import SymbolRest, node_client

pytestmark = pytest.mark.anyio


async def receive(chunks, headers=None):
    def respond(request):
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, headers=headers, stream=chunks)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        async with stream(client, "GET", "https://test.invalid/") as response:
            return await read_json(response)


@pytest.mark.parametrize("size", [31, 32, 33])
@pytest.mark.parametrize("declared", [False, True])
async def test_size_limit(size, declared, monkeypatch):
    monkeypatch.setattr(http_io, "MAX_RESPONSE_BYTES", 32)
    chunks = Chunks(b'{"ok":', b"true}", b" " * (size - 11))
    headers = {"content-length": str(size)} if declared else {}
    if size <= 32:
        assert await receive(chunks, headers) == {"ok": True}
        assert chunks.reads == 3
    else:
        with pytest.raises(Rejected, match="Response too large"):
            await receive(chunks, headers)
        assert chunks.reads == (0 if declared else 3)
    assert chunks.closed


@pytest.mark.parametrize("length", ["-1", "1.0", "+2", "x", "1,2", "", "0" * 21])
async def test_invalid_length(length):
    chunks = Chunks(b"{}")
    with pytest.raises(Rejected, match="Invalid Content-Length"):
        await receive(chunks, {"content-length": length})
    assert chunks.closed and chunks.reads == 0


async def test_stop_at_overflow(monkeypatch):
    monkeypatch.setattr(http_io, "MAX_RESPONSE_BYTES", 8)
    chunks = Chunks(b"{}   ", b"    ", b" ")
    with pytest.raises(Rejected, match="Response too large"):
        await receive(chunks, {"Content-Length": "5"})
    assert chunks.closed and chunks.reads == 2


@pytest.mark.parametrize(
    "encoding", ["gzip", "DEFLATE", "br", "zstd", "test", "identity, gzip", "identity, identity"]
)
async def test_compression_rejected_before_read(encoding):
    chunks = Chunks(b"{}")
    with pytest.raises(Rejected, match="Unsupported response encoding"):
        await receive(chunks, {"Content-Encoding": encoding})
    assert chunks.closed and chunks.reads == 0


async def test_identity_and_independent_objects():
    chunks = Chunks(b'[{"a":1},', b'{"a":2}]')
    assert await receive(chunks, {"Content-Encoding": "IdEnTiTy"}) == [{"a": 1}, {"a": 2}]
    assert chunks.closed


@pytest.mark.parametrize(
    "raw",
    [
        b'{"account":{},"account":{}}',
        b'{"account":{"mosaics":[{}],"mosaics":[]}}',
        b'{"mosaics":[{"id":"a","id":"b"}]}',
        b'{"mosaics":[{"amount":"1","amount":"0"}]}',
        b'{"restrictionFlags":0,"restrictionFlags":16385}',
        b'{"values":[],"values":[]}',
        b'{"hash":"a","hash":"b"}',
        b'{"meta":{"height":"1","height":"2"}}',
        b'{"transaction":{"signerPublicKey":"a","signerPublicKey":"b"}}',
        rb'{"private-marker":1,"private-\u006darker":2}',
        b'{"data":{"public_key":"one","public_key":"two"}}',
        b'{"data":{"signature":"one","signature":"two"}}',
    ],
)
async def test_duplicate_json_keys(raw):
    chunks = Chunks(raw)
    with pytest.raises(Rejected, match="^Duplicate JSON key$"):
        await receive(chunks)
    assert chunks.closed


@pytest.mark.parametrize(
    "raw",
    [
        b"{",
        b'"\xff"',
        pytest.param(b"[" * 2000 + b"]" * 2000, id="depth"),
        b"NaN",
        b"Infinity",
        b"-Infinity",
    ],
)
async def test_invalid_json(raw):
    chunks = Chunks(raw)
    with pytest.raises(Rejected, match="^Invalid JSON (response|constant)$"):
        await receive(chunks)
    assert chunks.closed


@pytest.mark.parametrize("stage", ["headers", "body"])
async def test_whole_request_timeout_and_reuse(stage, monkeypatch):
    monkeypatch.setattr(http_io, "REQUEST_TIMEOUT", 0.05)
    gate = asyncio.Event()
    chunks = Chunks(gate, b"{}")
    requests = []

    async def respond(request):
        requests.append(request.url.path)
        if request.url.path == "/next":
            return httpx.Response(200, stream=Chunks(b"{}"))
        if stage == "headers":
            await gate.wait()
        return httpx.Response(200, stream=chunks)

    async with httpx.AsyncClient(
        base_url="https://test.invalid", transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(TimeoutError):
            async with stream(client, "GET", "/slow") as response:
                await read_json(response)
        if stage == "body":
            assert chunks.closed and chunks.reads == 1
        async with stream(client, "GET", "/next") as response:
            assert await read_json(response) == {}
    assert requests == ["/slow", "/next"]


async def test_continuous_local_response_hits_absolute_deadline(monkeypatch, transit, chain):
    monkeypatch.setattr(http_io, "REQUEST_TIMEOUT", 0.20)
    requests, sent = [], []
    disconnected = asyncio.Event()

    async def serve(reader, writer):
        try:
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 22\r\n\r\n{}")
            for _ in range(20):
                writer.write(b" ")
                await writer.drain()
                sent.append(1)
                try:
                    async with asyncio.timeout(0.04):
                        if not await reader.read(1):
                            disconnected.set()
                            break
                except TimeoutError:
                    continue
        finally:
            writer.close()
            await writer.wait_closed()

    async with asyncio.TaskGroup() as group:
        server = await asyncio.start_server(lambda r, w: group.create_task(serve(r, w)), "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", timeout=0.15, trust_env=False
            ) as client:
                start = asyncio.get_running_loop().time()
                with pytest.raises(TimeoutError):
                    await SymbolRest(client).get("/chain/info")
                elapsed = asyncio.get_running_loop().time() - start
                async with asyncio.timeout(1):
                    await disconnected.wait()
    print(f"loopback: {elapsed:.3f}s, {len(sent)} spaced chunks")
    assert len(requests) == 1 and requests[0].startswith(b"GET /chain/info ")
    assert 1 < len(sent) < 20
    assert transit.inputs == chain.announced == []


async def test_client_defaults():
    for client in (node_client("https://test.invalid"), signer.vault_client("")):
        async with client:
            assert client.timeout.as_dict() == {"connect": 5, "write": 10, "read": 10, "pool": 5}
            assert not client.trust_env and not client.follow_redirects
    assert http_io.MAX_RESPONSE_BYTES == 1024**2 and http_io.REQUEST_TIMEOUT == 10


@pytest.mark.parametrize("service", ["rest", "vault"])
@pytest.mark.parametrize(
    "case", ["success", "invalid", "compressed", "oversized", "error", "status_only"]
)
async def test_client_rejects_response_cookies(service, case, monkeypatch):
    vault = service == "vault"
    test_token = "test-only"
    requests = []
    barrier = asyncio.Barrier(2)
    first = Chunks(b"{" if case == "invalid" else b"{}")

    async def respond(request):
        requests.append(request)
        headers = [
            ("Set-Cookie", "a=first; Path=/"),
            ("Set-Cookie", "a=second; Path=/"),
            ("Set-Cookie", "b=other; Path=/"),
        ]
        if len(requests) > 1:
            await barrier.wait()
            return httpx.Response(200, headers=headers, stream=Chunks(b"{}"))
        code = 200
        if case == "compressed":
            headers.append(("Content-Encoding", "gzip"))
        elif case == "oversized":
            headers.append(("Content-Length", str(http_io.MAX_RESPONSE_BYTES + 1)))
        elif case == "error":
            code = 500
        elif case == "status_only":
            code = 403 if vault else 202
        return httpx.Response(code, headers=headers, stream=first)

    # Inject only the transport during construction. Keep both production factories intact.
    transport = httpx.MockTransport(respond)
    with monkeypatch.context() as patch:
        factory = partial(httpx.AsyncClient, transport=transport)
        patch.setattr(signer if vault else rest, "httpx", SimpleNamespace(AsyncClient=factory))
        build = (
            partial(signer.vault_client, test_token)
            if vault
            else partial(node_client, "https://test.invalid")
        )
        client, other = build(), build()

    async def query():
        if vault:
            return await signer.vault_json(client, "GET", "transit/keys/test")
        return await SymbolRest(client).get("/node/info")

    async with client, other:
        assert client.cookies.jar is not other.cookies.jar
        if case == "status_only":
            if vault:
                async with stream(client, "GET", "auth/token/lookup-self") as response:
                    assert response.status_code == 403
            else:
                assert await SymbolRest(client).announce("D" * 64, {}) == {
                    "hash": "D" * 64,
                    "status": "announced",
                }
            assert first.reads == 0
        elif case == "success":
            assert await query() == {}
        else:
            with pytest.raises(httpx.HTTPStatusError if case == "error" else Rejected):
                await query()
        assert first.closed
        stored = len(client.cookies)
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            followups = [tasks.create_task(query()) for _ in range(2)]
        assert all(task.result() == {} for task in followups)
        assert len(requests) == 3
        for request in requests:
            if vault:
                assert request.headers["X-Vault-Token"] == test_token
            assert "cookie" not in request.headers
        assert stored == len(client.cookies) == 0


@pytest.mark.parametrize("code", [403, 200, 401, 500])
async def test_vault_lookup_status_only(tmp_path, monkeypatch, code):
    path = tmp_path / "runtime.token"
    path.write_text("test-only")
    path.chmod(0o600)
    monkeypatch.setattr(signer, "TOKEN_PATH", path)
    chunks = Chunks(b"unused")
    calls = []

    def respond(request):
        calls.append((request.method, request.url.path))
        assert request.headers["Accept-Encoding"] == "identity"
        assert request.headers["X-Vault-Token"] == path.read_text()
        return httpx.Response(code, stream=chunks)

    client = httpx.AsyncClient(
        base_url="http://vault.invalid/v1/", transport=httpx.MockTransport(respond)
    )

    def test_client(token):
        client.headers["X-Vault-Token"] = token
        return client

    monkeypatch.setattr(signer, "vault_client", test_client)
    if code == 403:
        async with signer.runtime_vault() as vault:
            assert vault is client and not vault.is_closed
    else:
        with pytest.raises(Rejected, match="Unexpected Vault privileges"):
            async with signer.runtime_vault():
                pytest.fail("unauthorized runtime")
    assert calls == [("GET", "/v1/auth/token/lookup-self")]
    assert client.is_closed and chunks.closed and chunks.reads == 0


async def test_huge_error_body_not_read():
    chunks = Chunks(b"unused")

    def respond(request):
        return httpx.Response(500, headers={"Content-Length": "9999999"}, stream=chunks)

    async with httpx.AsyncClient(
        base_url="https://test.invalid", transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(httpx.HTTPStatusError) as error:
            await SymbolRest(client).get("/chain/info")
    assert error.value.response.status_code == 500
    assert chunks.closed and chunks.reads == 0


@pytest.mark.parametrize("code", [202, 200, 400, 500])
@pytest.mark.parametrize("oversized", [False, True])
async def test_announce_never_reads_body(monkeypatch, code, oversized, wallet, chain, transit):
    from symbol_wallet.policy import FACADE

    original = chain.transport.handler
    chunks = Chunks(asyncio.Event(), b"unused")

    def respond(request):
        response = original(request)
        if request.method != "PUT":
            return response
        headers = {"Content-Length": "9999999"} if oversized else {}
        return httpx.Response(code, headers=headers, stream=chunks)

    monkeypatch.setattr(chain.transport, "handler", respond)
    async with asyncio.timeout(1):
        result = await wallet.transfer(wallet.policy.allowed_recipients[0], "1")
    (tx,) = chain.announced
    assert result == {
        "hash": str(FACADE.hash_transaction(tx)),
        "status": "announced" if code == 202 else "unknown",
    }
    assert len(transit.inputs) == chain.requests.count(("PUT", "/transactions")) == 1
    assert chunks.closed and chunks.reads == 0


@pytest.mark.parametrize("failure", ["deadline", "late-close", "unexpected"])
async def test_accepted_status_survives_close_failure(failure, monkeypatch):
    monkeypatch.setattr(http_io, "REQUEST_TIMEOUT", 0.05)

    class Closing(Chunks):
        async def aclose(self):
            self.closed = True
            if failure == "deadline":
                await asyncio.Event().wait()
            if failure == "unexpected":
                raise RuntimeError("close failed")
            raise httpx.ReadError("close failed")

    chunks = Closing(b"unused")
    async with httpx.AsyncClient(
        base_url="https://test.invalid",
        transport=httpx.MockTransport(lambda request: httpx.Response(202, stream=chunks)),
    ) as client:
        assert await SymbolRest(client).announce("A" * 64, {}) == {
            "hash": "A" * 64,
            "status": "announced",
        }
    assert chunks.closed and chunks.reads == 0


@pytest.mark.parametrize("status", [201, 302, 404, 500])
async def test_status_error_skips_body(chain, monkeypatch, status):
    chunks = Chunks(
        b'{"code":"wrong","code":"ResourceNotFound"}', b"!" * (http_io.MAX_RESPONSE_BYTES + 1)
    )
    monkeypatch.setattr(
        chain.transport, "handler", lambda request: httpx.Response(status, stream=chunks)
    )
    with pytest.raises(Rejected if status == 201 else httpx.HTTPStatusError):
        await chain.node.status("A" * 64, 50)
    assert chunks.closed and chunks.reads == 0


async def test_status_duplicate_code(chain, monkeypatch):
    chunks = Chunks(
        b'[{"hash":"' + b"A" * 64 + b'","group":"unconfirmed","code":"wrong","code":"Success"}]'
    )
    monkeypatch.setattr(chain.transport, "handler", lambda request: httpx.Response(200, stream=chunks))
    with pytest.raises(Rejected, match="Duplicate JSON key"):
        await chain.node.status("A" * 64, 50)
    assert chunks.closed and chunks.reads == 1

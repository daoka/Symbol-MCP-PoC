import json
from contextlib import asynccontextmanager

import httpx
import pytest
from conftest import json_response
from symbolchain.CryptoTypes import PublicKey
from symbolchain.symbol.Network import Address

from symbol_wallet.policy import ADDRESS, FACADE, MODIFY, OPERATION, TRANSFER, Rejected
from symbol_wallet.rest import SymbolRest

pytestmark = pytest.mark.anyio


def _address(seed):
    return FACADE.network.public_key_to_address(PublicKey(bytes([seed]) * 32))


WALLET = str(_address(1))
WALLET_HEX = Address(WALLET).bytes.hex().upper()
RECIPIENT = _address(2).bytes.hex().upper()
OTHER = _address(3).bytes.hex().upper()
ADDRESS_RULE = {"restrictionFlags": 16385, "values": [RECIPIENT]}
OPERATION_RULE = {"restrictionFlags": 16388, "values": [17232, 16724]}


def _record(rules, address=WALLET_HEX):
    return {"accountRestrictions": {"version": 1, "address": address, "restrictions": rules}}


@pytest.fixture
def lookup():
    requests = []

    async def query(response):
        def respond(request):
            requests.append(request)
            if isinstance(response, httpx.RequestError):
                raise response
            return response

        async with httpx.AsyncClient(
            base_url="https://test.invalid", transport=httpx.MockTransport(respond)
        ) as client:
            return await SymbolRest(client).restrictions(WALLET)

    yield query

    (request,) = requests
    assert request.method == "POST"
    assert str(request.url) == "https://test.invalid/restrictions/account"
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {"addresses": [WALLET]}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ([], {}),
        ([_record([ADDRESS_RULE])], {ADDRESS: {RECIPIENT}}),
        (
            [_record([ADDRESS_RULE, {"restrictionFlags": 16388, "values": [17232]}])],
            {ADDRESS: {RECIPIENT}, OPERATION: {MODIFY}},
        ),
        (
            [_record([ADDRESS_RULE, OPERATION_RULE])],
            {ADDRESS: {RECIPIENT}, OPERATION: {MODIFY, TRANSFER}},
        ),
        (
            [_record([{"restrictionFlags": 16385, "values": [OTHER, RECIPIENT]}])],
            {ADDRESS: {RECIPIENT, OTHER}},
        ),
    ],
    ids=["M1-01", "M1-02", "M1-03", "M1-04", "M1-05"],
)
async def test_restrictions_batch(lookup, body, expected):
    assert await lookup(json_response(200, body)) == expected


@pytest.mark.parametrize(
    ("status", "code", "message"),
    [
        (404, "ResourceNotFound", "/restrictions/account does not exist"),
        (404, "ResourceNotFound", f"no resource exists with id '{WALLET}'"),
        (405, "MethodNotAllowed", "method not allowed"),
        (429, "TooManyRequests", "rate limited"),
        (500, "InternalServerError", "internal error"),
        (302, "Found", "redirect"),
    ],
    ids=["M1-06", "M1-07", "M1-08", "M1-09", "M1-10", "redirect"],
)
async def test_restriction_http_error_is_not_an_empty_result(lookup, status, code, message):
    response = httpx.Response(status, json={"code": code, "message": message})
    with pytest.raises(httpx.HTTPStatusError) as error:
        await lookup(response)
    assert error.value.response is response


@pytest.mark.parametrize("status", [204, 201, 202], ids=["M1-11", "M1-12-created", "M1-12-accepted"])
async def test_restrictions_requires_http_200(lookup, status):
    response = httpx.Response(status) if status == 204 else httpx.Response(status, json=[])
    with pytest.raises(Rejected, match="Unexpected restrictions status"):
        await lookup(response)


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectError], ids=["M1-13", "M1-14"])
async def test_restriction_transport_error_is_propagated(lookup, error):
    with pytest.raises(error):
        await lookup(error("offline"))


@pytest.mark.parametrize("content", [b"null", b'{"private-marker":'], ids=["M1-16", "M1-17"])
async def test_reject_null_or_invalid_json(lookup, content):
    with pytest.raises(Rejected) as error:
        await lookup(httpx.Response(200, stream=httpx.ByteStream(content)))
    assert str(error.value) == "Invalid restrictions response"


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({}, id="M1-15"),
        pytest.param([_record([ADDRESS_RULE]), _record([OPERATION_RULE])], id="M1-18"),
        pytest.param([_record([ADDRESS_RULE], OTHER)], id="M1-19"),
        pytest.param([None], id="non-object-record"),
        pytest.param([{}], id="M1-20-missing"),
        pytest.param([{"accountRestrictions": []}], id="M1-20-type"),
        pytest.param(
            [{"accountRestrictions": {"version": 1, "restrictions": [ADDRESS_RULE]}}],
            id="missing-address",
        ),
        pytest.param(
            [{"accountRestrictions": {"version": 1, "address": WALLET_HEX}}], id="M1-21-missing"
        ),
        pytest.param([_record({})], id="M1-21-type"),
        pytest.param([_record([])], id="M1-22"),
    ],
)
async def test_reject_invalid_restrictions_record(lookup, body):
    with pytest.raises(Rejected, match="Invalid restrictions response"):
        await lookup(json_response(200, body))


@pytest.mark.parametrize(
    "rule",
    [
        pytest.param({"restrictionFlags": 1, "values": [RECIPIENT]}, id="M1-23"),
        pytest.param(ADDRESS_RULE, id="M1-24"),
        pytest.param({"restrictionFlags": 16388, "values": [17232, 17232]}, id="M1-25"),
        pytest.param(None, id="non-object-rule"),
        pytest.param({"values": [16724]}, id="missing-flags"),
        pytest.param({"restrictionFlags": 16388}, id="missing-values"),
        pytest.param({"restrictionFlags": 16388.0, "values": [16724]}, id="float-flags"),
        pytest.param({"restrictionFlags": 16388, "values": []}, id="empty-values"),
        pytest.param({"restrictionFlags": 16388, "values": 16724}, id="non-array-values"),
        pytest.param({"restrictionFlags": 16388, "values": [True]}, id="bool-operation"),
        pytest.param({"restrictionFlags": 16388, "values": ["16724"]}, id="string-operation"),
        pytest.param({"restrictionFlags": 16388, "values": [{}]}, id="object-operation"),
    ],
)
async def test_reject_entire_result_if_one_rule_is_invalid(lookup, rule):
    with pytest.raises(Rejected, match="Unexpected restriction"):
        await lookup(json_response(200, [_record([ADDRESS_RULE, rule])]))


async def test_reject_non_string_recipient(lookup):
    rule = {"restrictionFlags": 16385, "values": [123]}
    with pytest.raises(Rejected, match="Unexpected restriction"):
        await lookup(json_response(200, [_record([rule])]))


HASH = "AB" * 32
META = {"hash": HASH, "height": "48"}


@pytest.fixture
def confirmed():
    requests = []

    async def query(response):
        def respond(request):
            requests.append(request)
            if isinstance(response, httpx.RequestError):
                raise response
            return response

        async with httpx.AsyncClient(
            base_url="https://test.invalid",
            transport=httpx.MockTransport(respond),
            follow_redirects=True,
        ) as client:
            return await SymbolRest(client).confirmed_transaction(HASH.lower())

    yield query

    (request,) = requests
    assert request.method == "GET"
    assert str(request.url) == f"https://test.invalid/transactions/confirmed/{HASH}"


async def test_confirmed_transaction(confirmed):
    tx = {"version": 1, "type": 16720}
    assert await confirmed(json_response(200, {"meta": META, "transaction": tx})) == (48, tx)


@pytest.mark.parametrize("value", [None, True, HASH[:-1], HASH + "0", "Z" * 64, "../" + HASH])
async def test_confirmed_rejects_invalid_hash_before_http(chain, value):
    with pytest.raises(Rejected, match="Invalid hash"):
        await chain.node.confirmed_transaction(value)
    assert chain.requests == []


async def test_unknown_hash_is_not_a_confirmed_transaction(chain):
    assert await chain.node.status(HASH) == {"hash": HASH, "status": "not_found"}
    with pytest.raises(httpx.HTTPStatusError) as error:
        await chain.node.confirmed_transaction(HASH)
    assert error.value.response.status_code == 404
    assert chain.requests[-1] == ("GET", f"/transactions/confirmed/{HASH}")


@pytest.mark.parametrize("status", [201, 202, 204, 206, 302, 404, 429, 500])
async def test_confirmed_requires_http_200(confirmed, status):
    response = httpx.Response(
        status,
        headers={"Location": "https://private-marker.invalid"} if status == 302 else {},
        json={"meta": META, "transaction": {}, "message": "private-marker"},
    )
    with pytest.raises(httpx.HTTPStatusError if status >= 400 else Rejected) as error:
        await confirmed(response)
    assert "private-marker" not in str(error.value)


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectError])
async def test_confirmed_transport_failure(confirmed, error):
    with pytest.raises(error, match="offline"):
        await confirmed(error("offline"))


@pytest.mark.parametrize("content", [b"null", b'{"private-marker":', b"[]", b'"private-marker"'])
async def test_confirmed_invalid_json_or_object(confirmed, content):
    with pytest.raises(Rejected, match="^Invalid confirmed transaction response$"):
        await confirmed(httpx.Response(200, stream=httpx.ByteStream(content)))


@pytest.mark.parametrize(
    "body",
    [
        {"transaction": {}},
        {"meta": META},
        {"meta": [], "transaction": {}},
        {"meta": META, "transaction": []},
        {"meta": {"height": "48"}, "transaction": {}},
        {"meta": {"hash": HASH}, "transaction": {}},
        {"meta": {**META, "hash": "private-marker"}, "transaction": {}},
    ],
)
async def test_confirmed_invalid_envelope(confirmed, body):
    with pytest.raises(Rejected) as error:
        await confirmed(json_response(200, body))
    assert "private-marker" not in str(error.value)


@pytest.mark.parametrize("height", ["0", "-1", str(2**64), 48, True, 48.0, None, [], "1.0"])
async def test_confirmed_invalid_height(confirmed, height):
    body = {"meta": {**META, "height": height}, "transaction": {}}
    with pytest.raises(Rejected, match="Invalid (REST integer|confirmed height)"):
        await confirmed(json_response(200, body))


XYM_ID = "72C0212E67A08BCE"
OTHER_ID = "000000000000000A"
ACCOUNT_PATH = f"/accounts/{WALLET}"
STATUS_PATH = "/transactionStatus"
STATUS = {"hash": HASH, "group": "confirmed", "code": "Success", "height": "50"}


@asynccontextmanager
async def single_response(path, response, method="GET"):
    requests = []

    def respond(request):
        requests.append((request.method, str(request.url)))
        if isinstance(response, httpx.RequestError):
            raise response
        return response

    async with httpx.AsyncClient(
        base_url="https://test.invalid", transport=httpx.MockTransport(respond), follow_redirects=True
    ) as client:
        yield SymbolRest(client)
    assert requests == [(method, f"https://test.invalid{path}")]


def _mosaic(mosaic_id=XYM_ID, amount="1000001"):
    return {"id": mosaic_id, "amount": amount}


@pytest.mark.parametrize(
    ("mosaics", "expected"),
    [
        ([_mosaic()], 1000001),
        ([_mosaic(XYM_ID.lower())], 1000001),
        ([_mosaic("72c0212E67a08BCE")], 1000001),
        ([_mosaic(), _mosaic(OTHER_ID, "2")], 1000001),
        ([_mosaic(OTHER_ID, "2"), _mosaic()], 1000001),
        ([_mosaic(OTHER_ID)], 0),
        ([], 0),
        ([_mosaic(amount="0")], 0),
        ([_mosaic(amount="1")], 1),
        ([_mosaic(amount=str(2**64 - 1))], 2**64 - 1),
    ],
    ids=[f"M3-{i:02}" for i in range(1, 11)],
)
async def test_balance(chain, mosaics, expected):
    chain.mosaics = mosaics
    result = await chain.node.balance(WALLET)
    assert type(result) is int and result == expected
    assert chain.requests == [("GET", ACCOUNT_PATH)]


@pytest.mark.parametrize(
    "value",
    [
        ...,
        None,
        1,
        True,
        "",
        XYM_ID[:-1],
        XYM_ID + "0",
        "G" * 16,
        "0x" + XYM_ID,
        "0x" + XYM_ID[2:],
        " " + XYM_ID,
        XYM_ID + "\n",
        "+" + XYM_ID[1:],
        "-" + XYM_ID[1:],
        "０" + XYM_ID[1:],
        "Ａ" + XYM_ID[1:],
        "1_23" + XYM_ID[4:],
    ],
)
async def test_balance_invalid_id(chain, value):
    chain.mosaics = [{"amount": "1"} if value is ... else _mosaic(value)]
    with pytest.raises(Rejected, match="^Invalid mosaic ID$"):
        await chain.node.balance(WALLET)
    assert chain.requests == [("GET", ACCOUNT_PATH)]


@pytest.mark.parametrize(
    "mosaics",
    [
        [_mosaic(), _mosaic()],
        [_mosaic(), _mosaic(XYM_ID.lower(), "2000000")],
        [_mosaic(OTHER_ID), _mosaic(OTHER_ID)],
        [_mosaic(OTHER_ID), _mosaic(OTHER_ID.lower())],
        [_mosaic(), _mosaic(OTHER_ID), _mosaic(OTHER_ID.lower())],
    ],
    ids=["M3-21", "M3-22", "M3-23", "M3-24", "M3-25"],
)
async def test_balance_rejects_duplicate_id(chain, mosaics):
    chain.mosaics = mosaics
    with pytest.raises(Rejected, match="^Duplicate mosaic$"):
        await chain.node.balance(WALLET)
    assert chain.requests == [("GET", ACCOUNT_PATH)]


@pytest.mark.parametrize(
    "value",
    [
        ...,
        None,
        0,
        True,
        1.0,
        "-1",
        "1.0",
        "1e2",
        "NaN",
        "Infinity",
        "",
        " 1",
        "1 ",
        "1\n",
        str(2**64),
        pytest.param("9" * 5000, id="M3-35"),
    ],
)
async def test_balance_invalid_amount(chain, value):
    chain.mosaics = [{"id": XYM_ID} if value is ... else _mosaic(amount=value)]
    with pytest.raises(Rejected, match="^Invalid REST integer$"):
        await chain.node.balance(WALLET)
    assert chain.requests == [("GET", ACCOUNT_PATH)]


@pytest.mark.parametrize("prefix", [[], [_mosaic()]], ids=["M3-36", "M3-37"])
async def test_balance_invalid_other_mosaic(chain, prefix):
    chain.mosaics = [*prefix, _mosaic(OTHER_ID, "-1")]
    with pytest.raises(Rejected, match="^Invalid REST integer$"):
        await chain.node.balance(WALLET)
    assert chain.requests == [("GET", ACCOUNT_PATH)]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"account": None},
        {"account": []},
        {"account": {"address": OTHER, "mosaics": []}},
        {"account": {"mosaics": []}},
        {"account": {"address": WALLET_HEX}},
        *[
            {"account": {"address": WALLET_HEX, "mosaics": v}}
            for v in (None, {}, "bad", [None], [[]], ["bad"])
        ],
    ],
)
async def test_balance_invalid_structure(body):
    async with single_response(ACCOUNT_PATH, json_response(200, body)) as node:
        with pytest.raises(Rejected, match="^Invalid (account|mosaic)$"):
            await node.balance(WALLET)


@pytest.mark.parametrize("version", [..., None, 0, -1, 2, 999, "1", 1.0, True, False, [], {}])
async def test_restriction_version(lookup, version):
    record = _record([ADDRESS_RULE, OPERATION_RULE])
    if version is ...:
        del record["accountRestrictions"]["version"]
    else:
        record["accountRestrictions"]["version"] = version
    with pytest.raises(Rejected, match="^Invalid restrictions response$"):
        await lookup(json_response(200, [record]))


@pytest.mark.parametrize("status", [201, 202, 204, 206])
async def test_get_requires_200(status):
    response = httpx.Response(status) if status == 204 else httpx.Response(status, json={"valid": True})
    async with single_response("/node/info", response) as node:
        with pytest.raises(Rejected, match="Unexpected REST status"):
            await node.get("/node/info")


@pytest.mark.parametrize("status", [301, 302, 307, 308, 400, 401, 403, 404, 429, 500, 503])
async def test_get_rejects_http_errors_without_following_redirects(status):
    response = httpx.Response(
        status,
        headers={"Location": "https://redirect.invalid/"} if status < 400 else {},
        json={"code": "ResourceNotFound", "message": "private-marker"},
    )
    async with single_response(ACCOUNT_PATH, response) as node:
        with pytest.raises(httpx.HTTPStatusError) as error:
            await node.balance(WALLET)
    assert error.value.response is response
    assert "private-marker" not in str(error.value)


async def test_status_request(chain):
    assert await chain.node.status(HASH.lower()) == {"hash": HASH, "status": "not_found"}
    assert chain.requests == [("GET", "/chain/info"), ("POST", STATUS_PATH)]
    assert chain.status_queries == [HASH]


@pytest.mark.parametrize("value", [None, True, HASH[:-1], HASH + "0", "Z" * 64, "../" + HASH])
async def test_status_invalid_hash(chain, value):
    with pytest.raises(Rejected, match="Invalid hash"):
        await chain.node.status(value)
    assert chain.requests == []


async def test_status_supplied_height():
    async with single_response(STATUS_PATH, json_response(200, [STATUS]), "POST") as node:
        assert await node.status(HASH, 51) == {"hash": HASH, "status": "finalized", "height": "50"}


@pytest.mark.parametrize(
    "content", [b'{"private-marker":', b"\xff", b"null", b"{}", b'""', b'"private-marker"']
)
async def test_status_invalid_body(content):
    response = httpx.Response(200, stream=httpx.ByteStream(content))
    async with single_response(STATUS_PATH, response, "POST") as node:
        with pytest.raises(Rejected, match="^Invalid (REST|transaction status) response$"):
            await node.status(HASH, 50)


OTHER_STATUS = dict(STATUS, hash="C" * 64)


@pytest.mark.parametrize(
    "body",
    [
        [None],
        [{}],
        [OTHER_STATUS],
        [dict(STATUS, hash=HASH.lower())],
        [STATUS, STATUS],
        [STATUS, OTHER_STATUS],
        [dict(STATUS, group="unknown")],
        [dict(STATUS, code="Failure_Other")],
        [dict(STATUS, group="unconfirmed", code=None)],
        [dict(STATUS, group="failed")],
        [dict(STATUS, group="failed", code=None)],
        [dict(STATUS, group="failed", code="Failure_")],
        [dict(STATUS, group="failed", code="Failure_" + "A" * 121)],
        [dict(STATUS, height="0")],
        [dict(STATUS, height=str(2**64))],
        [dict(STATUS, height=50)],
        [{"hash": HASH, "group": "confirmed", "code": "Success"}],
    ],
)
async def test_status_invalid_array(body):
    async with single_response(STATUS_PATH, json_response(200, body), "POST") as node:
        with pytest.raises(Rejected):
            await node.status(HASH, 50)


@pytest.mark.parametrize(
    "content",
    [
        b'{"private-marker":',
        b"null",
        b"[]",
        b'"private-marker"',
        b"{}",
        b'{"code":null}',
        b'{"code":404}',
        b'{"code":[]}',
        b'{"code":"private-marker"}',
        b'{"code":"ResourceNotFound"}',
        b'{"code":"ResourceNotFound","message":"/transactionStatus does not exist"}',
    ],
)
async def test_status_404_is_error(content):
    response = httpx.Response(404, stream=httpx.ByteStream(content))
    async with single_response(STATUS_PATH, response, "POST") as node:
        with pytest.raises(httpx.HTTPStatusError) as error:
            await node.status(HASH, 50)
    assert error.value.response is response


@pytest.mark.parametrize("status", [201, 202, 204, 206, 301, 302, 307, 308, 429, 500, 503])
async def test_status_requires_200(status):
    response = httpx.Response(
        status, headers={"Location": "https://redirect.invalid/"}, stream=httpx.ByteStream(b"[]")
    )
    async with single_response(STATUS_PATH, response, "POST") as node:
        with pytest.raises(Rejected if status < 300 else httpx.HTTPStatusError):
            await node.status(HASH, 50)


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectError])
async def test_status_transport_failure(error):
    async with single_response(STATUS_PATH, error("offline"), "POST") as node:
        with pytest.raises(error, match="offline"):
            await node.status(HASH, 50)


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectError, httpx.ConnectTimeout])
async def test_get_transport_failure(error):
    async with single_response(ACCOUNT_PATH, error("offline")) as node:
        with pytest.raises(error, match="offline"):
            await node.balance(WALLET)


@pytest.mark.parametrize(
    ("status", "expected"), [(202, "announced"), (200, "unknown"), (503, "unknown")]
)
async def test_announce_status_contract(status, expected):
    async with single_response("/transactions", httpx.Response(status), "PUT") as node:
        assert await node.announce(HASH, {"payload": "00"}) == {"hash": HASH, "status": expected}

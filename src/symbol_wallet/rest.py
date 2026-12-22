import asyncio
import re

import httpx
from symbolchain.symbol.Network import Address

from .http_io import HTTP_TIMEOUT, cookie_jar, read_json, stream
from .policy import ADDRESS, FACADE, OPERATION, XYM, check


def uint64(value):
    check(
        isinstance(value, str) and re.fullmatch("[0-9]{1,20}", value) and int(value) < 2**64,
        "Invalid REST integer",
    )
    return int(value)


def node_client(url):
    return httpx.AsyncClient(base_url=url, timeout=HTTP_TIMEOUT, trust_env=False, cookies=cookie_jar())


def _transaction_hash(value):
    check(isinstance(value, str) and re.fullmatch("[A-Fa-f0-9]{64}", value), "Invalid hash")
    return value.upper()


class SymbolRest:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def get(self, path):
        async with stream(self.client, "GET", path) as response:
            response.raise_for_status()
            check(response.status_code == 200, "Unexpected REST status")
            body = await read_json(response, "Invalid REST response")
        check(isinstance(body, dict), "Invalid REST response")
        return body

    async def verify_network(self):
        node = await self.get("/node/info")
        check(
            type(node["networkIdentifier"]) is int
            and node["networkIdentifier"] == FACADE.network.identifier
            and node["networkGenerationHashSeed"].upper() == str(FACADE.network.generation_hash_seed),
            "Node network mismatch",
        )
        props = await self.get("/network/properties")
        network = props["network"]
        epoch = int(FACADE.network.datetime_converter.epoch.timestamp())
        check(
            network["identifier"] == "testnet"
            and network["generationHashSeed"].upper() == str(FACADE.network.generation_hash_seed)
            and network["epochAdjustment"] == f"{epoch}s"
            and props["chain"]["currencyMosaicId"].replace("'", "").upper() == f"0X{XYM:016X}",
            "Testnet properties mismatch",
        )
        return uint64(props["plugins"]["restrictionaccount"]["maxAccountRestrictionValues"])

    async def restrictions(self, address):
        async with stream(
            self.client, "POST", "/restrictions/account", json={"addresses": [address]}
        ) as response:
            response.raise_for_status()
            check(response.status_code == 200, "Unexpected restrictions status")
            body = await read_json(response, "Invalid restrictions response")

        check(isinstance(body, list) and len(body) <= 1, "Invalid restrictions response")
        if not body:
            return {}
        check(isinstance(body[0], dict), "Invalid restrictions response")
        data = body[0].get("accountRestrictions")
        check(
            isinstance(data, dict)
            and type(data.get("version")) is int
            and data["version"] == 1
            and data.get("address") == Address(address).bytes.hex().upper()
            and isinstance(data.get("restrictions"), list)
            and data["restrictions"],
            "Invalid restrictions response",
        )
        rules = {}
        for rule in data["restrictions"]:
            check(isinstance(rule, dict), "Unexpected restriction")
            flag, values = rule.get("restrictionFlags"), rule.get("values")
            check(
                type(flag) is int
                and flag in (ADDRESS, OPERATION)
                and flag not in rules
                and isinstance(values, list)
                and values
                and all(type(v) is (int if flag == OPERATION else str) for v in values)
                and len(values) == len(set(values)),
                "Unexpected restriction",
            )
            rules[flag] = set(values)
        return rules

    async def balance(self, address):
        account = (await self.get(f"/accounts/{address}")).get("account")
        check(
            isinstance(account, dict)
            and account.get("address") == Address(address).bytes.hex().upper()
            and isinstance(account.get("mosaics"), list),
            "Invalid account",
        )
        balances = {}
        for mosaic in account["mosaics"]:
            check(isinstance(mosaic, dict), "Invalid mosaic")
            mosaic_id = mosaic.get("id")
            check(
                isinstance(mosaic_id, str) and re.fullmatch("[0-9A-Fa-f]{16}", mosaic_id),
                "Invalid mosaic ID",
            )
            mosaic_id = int(mosaic_id, 16)
            check(mosaic_id not in balances, "Duplicate mosaic")
            balances[mosaic_id] = uint64(mosaic.get("amount"))
        return balances.get(XYM, 0)

    async def announce(self, tx_hash, body, *, deadline=None):
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError
        # Once PUT starts, failure to receive a response does not imply rejection.
        status = "unknown"
        try:
            async with stream(
                self.client, "PUT", "/transactions", json=body, deadline=deadline
            ) as response:
                if response.status_code == 202:
                    status = "announced"
        except Exception:
            # Keep the hash even on unexpected transport/close errors, and any observed 202.
            # External asyncio.CancelledError propagates (it derives from BaseException).
            pass
        return {"hash": tx_hash, "status": status}

    async def finalized_height(self):
        info = await self.get("/chain/info")
        height = uint64(info["latestFinalizedBlock"]["height"])
        check(height <= uint64(info["height"]), "Invalid finalized height")
        return height

    async def confirmed_transaction(self, tx_hash):
        tx_hash = _transaction_hash(tx_hash)
        async with stream(self.client, "GET", f"/transactions/confirmed/{tx_hash}") as response:
            if response.is_error:
                raise httpx.HTTPStatusError(
                    "Confirmed transaction unavailable", request=response.request, response=response
                )
            check(response.status_code == 200, "Unexpected confirmed transaction status")
            body = await read_json(response, "Invalid confirmed transaction response")

        check(isinstance(body, dict), "Invalid confirmed transaction response")
        meta, transaction = body.get("meta"), body.get("transaction")
        check(isinstance(meta, dict) and isinstance(transaction, dict), "Invalid confirmed transaction")
        check(meta.get("hash") == tx_hash, "Unexpected confirmed transaction hash")
        height = uint64(meta.get("height"))
        check(height > 0, "Invalid confirmed height")
        return height, transaction

    async def status(self, tx_hash, finalized_height=None):
        tx_hash = _transaction_hash(tx_hash)
        result = {"hash": tx_hash}
        # Sample the finalized boundary first to avoid using a pre-reorg confirmation.
        if finalized_height is None:
            finalized_height = await self.finalized_height()
        async with stream(
            self.client, "POST", "/transactionStatus", json={"hashes": [tx_hash]}
        ) as response:
            response.raise_for_status()
            check(response.status_code == 200, "Unexpected REST status")
            body = await read_json(response, "Invalid REST response")

        check(isinstance(body, list) and len(body) <= 1, "Invalid transaction status response")
        if not body:
            return dict(result, status="not_found")
        data = body[0]
        check(isinstance(data, dict), "Invalid transaction status")
        check(data.get("hash") == tx_hash, "Unexpected status hash")
        group = data.get("group")
        code = data.get("code")
        if group == "failed":
            check(
                isinstance(code, str) and re.fullmatch("Failure_[A-Za-z0-9_]{1,120}", code),
                "Invalid failure code",
            )
            return dict(result, status=group, code=code)
        check(group in ("unconfirmed", "confirmed") and code == "Success", "Unknown status")
        if group == "confirmed":
            height = uint64(data.get("height"))
            check(height > 0, "Invalid height")
            result["height"] = str(height)
            if height <= finalized_height:
                group = "finalized"
        return dict(result, status=group)

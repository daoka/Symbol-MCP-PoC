import asyncio
import logging
import os
from contextlib import contextmanager
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from .policy import SCALE, Config, Rejected, check
from .rest import SymbolRest, node_client
from .signer import VaultSigner, runtime_vault
from .wallet import STATE_PATH, Wallet

RecipientInput = Annotated[
    str,
    Field(
        description=(
            "Allowlisted Symbol Testnet address with a valid checksum. "
            "Use 39 uppercase Base32 characters without hyphens. No namespace aliases."
        ),
        json_schema_extra={"minLength": 39, "maxLength": 39, "pattern": "^T[A-Z2-7]{38}$"},
    ),
]
AmountInput = Annotated[
    str,
    Field(
        description=(
            "Positive XYM decimal string with up to 14 integer and 6 fractional digits. "
            "Minimum 0.000001 XYM. The atomic amount must fit in uint64. "
            "No signs, whitespace, exponents or unnecessary leading zeros."
        ),
        json_schema_extra={
            "minLength": 1,
            "maxLength": 21,
            "pattern": r"^(0|[1-9][0-9]{0,13})(\.[0-9]{1,6})?$",
            "not": {"pattern": r"^0(\.0{1,6})?$|[\r\n]"},
        },
    ),
]
TransactionHashInput = Annotated[
    str,
    Field(
        description="64 hexadecimal characters, uppercase or lowercase, without a 0x prefix.",
        json_schema_extra={"minLength": 64, "maxLength": 64, "pattern": "^[A-Fa-f0-9]{64}$"},
    ),
]


class WalletServer(FastMCP):
    async def list_tools(self):
        tools = await super().list_tools()
        for tool in tools:
            tool.inputSchema = {**tool.inputSchema, "additionalProperties": False}
        return tools

    async def call_tool(self, name, arguments):
        # Reject extra fields before FastMCP can silently discard them.
        tools = {tool.name: tool for tool in await self.list_tools()}
        if name not in tools or set(arguments) != set(tools[name].inputSchema["properties"]):
            raise ValueError("Invalid wallet tool or arguments")
        if not all(isinstance(value, str) for value in arguments.values()):
            raise ValueError("Expected string arguments")
        return await super().call_tool(name, arguments)


def create_server(wallet: Wallet):
    server = WalletServer("Symbol Testnet Wallet", log_level="WARNING")

    @contextmanager
    def tool_errors():
        try:
            yield
        except Rejected as exc:
            raise ValueError(str(exc)) from None
        except Exception:
            # Never expose raw HTTP, configuration or Vault errors to the client.
            raise ValueError("Wallet operation unavailable") from None

    @server.tool()
    def get_wallet_info() -> dict[str, str]:
        """Return the Testnet address, public key and network."""
        with tool_errors():
            return wallet.get_wallet_info()

    @server.tool()
    async def get_balance() -> dict[str, str]:
        """Return XYM balance in atomic and display units as decimal strings."""
        with tool_errors():
            return await wallet.get_balance()

    limit = wallet.policy.max_transfer_amount
    max_xym = f"{limit // SCALE}.{limit % SCALE:06d}"

    @server.tool(
        description=(
            "Send decimal XYM to a permitted Testnet address. "
            "Use a positive decimal string with up to 6 fractional digits. "
            f"Minimum 0.000001 XYM. Maximum {max_xym} XYM per transfer. "
            "This operation moves funds. Announced means accepted for processing. "
            "Only finalized indicates finality. Unknown means the submission result is uncertain. "
            "Never automatically retry after an unknown result, timeout, cancellation, or lost response. "
            "A transfer may complete even after a client-side timeout. "
            "Check the original hash with get_transaction_status when available. "
            "If no hash is available, require manual verification before retrying."
        )
    )
    async def transfer(recipient: RecipientInput, amount: AmountInput) -> dict[str, str]:
        with tool_errors():
            return await wallet.transfer(recipient, amount)

    @server.tool(
        description=(
            "Check the original 64-hex Symbol transaction hash. "
            "A not_found result does not prove that the transaction was never sent. "
            "Confirmed transactions may still await finality. Only finalized indicates finality."
        )
    )
    async def get_transaction_status(tx_hash: TransactionHashInput) -> dict[str, str]:
        with tool_errors():
            return await wallet.get_transaction_status(tx_hash)

    return server


def main():
    asyncio.run(async_main())


async def async_main():
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        check("VAULT_TOKEN" not in os.environ, "Do not pass admin credentials")
        config = Config.load()
        async with runtime_vault() as vault, node_client(config.node_url) as client:
            wallet = await Wallet.create(
                config,
                VaultSigner(vault, config.vault),
                SymbolRest(client),
                STATE_PATH,
            )
            await create_server(wallet).run_stdio_async()
    except Rejected as exc:
        raise SystemExit(str(exc)) from None
    except Exception:
        raise SystemExit(
            "Startup failed. Check configuration, runtime token, Vault and Testnet REST."
        ) from None


if __name__ == "__main__":
    main()

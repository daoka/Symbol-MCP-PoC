"""Launch the actual MCP entry point with an isolated Vault and offline Testnet."""

import asyncio
import json
import os
from contextlib import nullcontext
from pathlib import Path

from conftest import config_owners, mock_chain

from symbol_wallet import policy, server, signer
from symbol_wallet.policy import Config


async def main():
    policy.CONFIG_PATH = Path.home() / "etc/symbol-wallet-mcp/config.yaml"
    signer.VAULT_URL = os.environ["TEST_VAULT_URL"]
    with config_owners(policy.CONFIG_PATH):
        config = Config.load()
        async with mock_chain(config, json.loads(os.environ["TEST_TRANSACTIONS"])) as chain:
            chain.rules = config.policy.expected()
            server.node_client = lambda url: nullcontext(chain.node.client)
            await server.async_main()


if __name__ == "__main__":
    asyncio.run(main())

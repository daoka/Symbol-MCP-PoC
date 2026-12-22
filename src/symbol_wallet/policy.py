import os
import re
import stat
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator
from symbolchain import sc
from symbolchain.facade.SymbolFacade import SymbolFacade
from symbolchain.symbol.Network import Address

CONFIG_PATH = Path("/etc/symbol-wallet-mcp/config.yaml")
FACADE = SymbolFacade("testnet")
XYM = 0x72C0212E67A08BCE
SCALE = 1_000_000
LIFETIME_MS = 2 * 60 * 60 * 1000
ADDRESS = (sc.AccountRestrictionFlags.ADDRESS | sc.AccountRestrictionFlags.OUTGOING).value
OPERATION = (sc.AccountRestrictionFlags.TRANSACTION_TYPE | sc.AccountRestrictionFlags.OUTGOING).value
MODIFY = sc.TransactionType.ACCOUNT_OPERATION_RESTRICTION.value
TRANSFER = sc.TransactionType.TRANSFER.value
Limit = Annotated[int, Field(strict=True, gt=0, lt=2**64)]


class Rejected(ValueError):
    """Only constant, public messages may be exposed to MCP."""


def check(condition, message):
    if not condition:
        raise Rejected(message)


def parse_amount(value: str) -> int:
    check(
        isinstance(value, str) and re.fullmatch(r"(0|[1-9][0-9]{0,13})(\.[0-9]{1,6})?", value),
        "Invalid XYM decimal",
    )
    whole, _, fraction = value.partition(".")
    amount = int(whole) * SCALE + int(fraction.ljust(6, "0"))
    check(0 < amount < 2**64, "Invalid amount")
    return amount


def validate_address(value: str):
    check(
        isinstance(value, str)
        and re.fullmatch("[A-Z2-7]{39}", value)
        and str(Address(value)) == value
        and FACADE.network.is_valid_address(Address(value)),
        "Invalid Testnet address",
    )
    return value


class VaultConfig(BaseModel, frozen=True, extra="forbid"):
    key_name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    key_version: Limit = Field(le=1)


class Policy(BaseModel, frozen=True, extra="forbid"):
    max_transfer_amount: Limit
    max_fee: Limit
    allow_namespace_alias: Annotated[bool, Field(strict=True)]
    allowed_recipients: tuple[str, ...]

    @field_validator("allow_namespace_alias")
    @classmethod
    def no_alias(cls, value):
        check(not value, "Aliases disabled")
        return value

    @field_validator("allowed_recipients", mode="before")
    @classmethod
    def recipients(cls, values):
        check(isinstance(values, list) and 0 < len(values) <= 255, "Expected a nonempty address list")
        addresses = tuple(validate_address(value) for value in values)
        check(len(set(addresses)) == len(addresses), "Duplicate recipient")
        return addresses

    def expected(self, step=3):
        rules = {}
        if step >= 1:
            rules[ADDRESS] = {Address(a).bytes.hex().upper() for a in self.allowed_recipients}
        if step >= 2:
            rules[OPERATION] = {MODIFY} if step == 2 else {MODIFY, TRANSFER}
        return rules

    def check_input(self, recipient, amount):
        check(validate_address(recipient) in self.allowed_recipients, "Recipient denied")
        check(type(amount) is int and 0 < amount <= self.max_transfer_amount, "Amount denied")

    def validate(self, tx, public_key, recipient, amount, restrictions, now):
        check(
            type(tx) is sc.TransferTransactionV1
            and tx.type_ == sc.TransactionType.TRANSFER
            and tx.version == 1
            and not tx.message,
            "Only plain Transfer V1 allowed",
        )
        check(tx.network == sc.NetworkType.TESTNET, "Wrong network")
        check(
            tx.signer_public_key.bytes == public_key.bytes and not any(tx.signature.bytes),
            "Invalid signer",
        )
        check(0 < tx.fee.value <= self.max_fee, "Fee denied")
        check(60_000 <= tx.deadline.value - now <= LIFETIME_MS, "Invalid deadline")
        address = Address(tx.recipient_address.bytes)
        check(not address.is_alias() and str(address) == recipient, "Recipient mismatch")
        check(len(tx.mosaics) == 1 and tx.mosaics[0].mosaic_id.value == XYM, "Only XYM allowed")
        actual = tx.mosaics[0].amount.value
        self.check_input(str(address), actual)
        check(amount == actual, "Amount mismatch")
        check(restrictions == self.expected(), "Account restrictions mismatch")


class ConfigLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        check(len(mapping) == len(node.value), "Duplicate configuration key")
        return mapping


def _decimal_int(loader, node):
    check(
        isinstance(node, yaml.ScalarNode)
        and node.style is None
        and re.fullmatch(r"(?:0|[1-9][0-9]{0,19})", node.value),
        "Invalid configuration integer",
    )
    return int(node.value, 10)


ConfigLoader.add_constructor("tag:yaml.org,2002:int", _decimal_int)


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    network: Literal["testnet"]
    node_url: str
    vault: VaultConfig
    policy: Policy

    @field_validator("node_url")
    @classmethod
    def node(cls, value):
        url = urlsplit(value)
        check(
            url.scheme == "https"
            and url.hostname
            and url.username is None
            and not url.query
            and not url.fragment
            and url.path in ("", "/")
            and (url.port is None or url.port > 0)
            and not re.search(r"[\\\s]", value),
            "Expected HTTPS REST origin",
        )
        return value.rstrip("/")

    @classmethod
    def load(cls):
        check("WALLET_CONFIG" not in os.environ, "WALLET_CONFIG is no longer supported")
        try:
            content = _read_config()
            return cls.model_validate(yaml.load(content, Loader=ConfigLoader))
        except Rejected:
            raise
        except (OSError, ValueError, yaml.YAMLError):
            raise Rejected("Cannot read or validate wallet configuration") from None


def _read_config():
    # Trust the OS-managed /etc prefix (a symlink on macOS), not the dedicated directory.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    directory = os.open(CONFIG_PATH.parent, flags | os.O_DIRECTORY)
    try:
        info = os.fstat(directory)
        check(
            stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
            "Unsafe configuration directory",
        )
        fd = os.open(CONFIG_PATH.name, flags, dir_fd=directory)
        try:
            info = os.fstat(fd)
            check(
                stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
                "Unsafe configuration file",
            )
            with os.fdopen(fd, encoding="utf-8", closefd=False) as stream:
                return stream.read()
        finally:
            os.close(fd)
    finally:
        os.close(directory)

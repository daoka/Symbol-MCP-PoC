import pytest
from pydantic import ValidationError
from symbolchain import sc
from symbolchain.symbol.Network import Address

from symbol_wallet.policy import XYM, Config, Rejected, parse_amount, validate_address
from symbol_wallet.wallet import build_transaction


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0.000001", 1),
        ("1", 1000000),
        ("1.20", 1200000),
        ("10.000000", 10000000),
        ("18446744073709.551615", 2**64 - 1),
    ],
)
def test_parse_amount(value, expected):
    assert parse_amount(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "0",
        "0.000000",
        "-1",
        "1.1234567",
        "1.0000000",
        "1e2",
        "+1",
        "1.",
        ".2",
        "01",
        "１２",
        "18446744073709.551616",
        " 1",
        "2\n",
        "",
        1,
        1.5,
        True,
        None,
    ],
)
def test_reject_invalid_decimal(value):
    with pytest.raises(Rejected):
        parse_amount(value)


@pytest.mark.parametrize(
    ("section", "name", "value"),
    [
        ("policy", "max_fee", False),
        ("policy", "max_transfer_amount", -1),
        ("policy", "allowed_recipients", []),
        ("policy", "allowed_recipients", ["bad"]),
        ("policy", "allow_namespace_alias", True),
        ("vault", "key_version", 2),
        ("vault", "key_name", "../keys"),
        ("vault", "token", "forbidden"),
        (None, "network", "mainnet"),
        (None, "node_url", "http://example.org"),
        (None, "node_url", "https://a:b@example.org"),
    ],
)
def test_invalid_setup(config, section, name, value):
    data = config.model_dump(mode="json")
    target = data[section] if section else data
    target[name] = value
    with pytest.raises(ValidationError):
        Config.model_validate(data)


def test_reject_noncanonical_address(config):
    address = config.policy.allowed_recipients[0]
    assert address.endswith("Q")
    alternate = address[:-1] + "R"
    assert Address(address) == Address(alternate)
    with pytest.raises(Rejected):
        validate_address(alternate)


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("network", sc.NetworkType.MAINNET),
        ("type_", sc.TransactionType.MOSAIC_DEFINITION),
        ("version", 2),
        ("signer_public_key", sc.PublicKey(bytes(32))),
        ("fee", sc.Amount(1000001)),
        ("deadline", sc.Timestamp(0)),
        ("deadline", sc.Timestamp(2**63)),
        ("recipient_address", sc.UnresolvedAddress(bytes([0x99]) + bytes(23))),
        ("mosaics", []),
        ("message", b"extra"),
        ("amount", sc.Amount(0)),
        ("amount", sc.Amount(2)),
        ("mosaic_id", sc.UnresolvedMosaicId(12)),
        ("mosaic_id", sc.UnresolvedMosaicId(2**63)),
    ],
)
@pytest.mark.anyio
async def test_validates_actual_transaction(config, transit, field, invalid):
    from symbol_wallet.policy import FACADE

    policy = config.policy
    key = await transit.signer.public_key()
    recipient = policy.allowed_recipients[0]
    tx = build_transaction(
        {
            "type": "transfer_transaction_v1",
            "recipient_address": recipient,
            "mosaics": [{"mosaic_id": XYM, "amount": 1}],
        },
        key,
        policy.max_fee,
    )
    target = tx.mosaics[0] if field in ("amount", "mosaic_id") else tx
    setattr(target, field, invalid)

    with pytest.raises(Rejected):
        policy.validate(tx, key, recipient, 1, policy.expected(), FACADE.now().timestamp)


def test_duplicate_policy_key_is_not_silently_overridden(installed_config, config):
    import yaml

    path = installed_config
    content = yaml.safe_dump(config.model_dump(mode="json"))
    path.write_text(content.replace("  max_fee:", "  max_fee: 100\n  max_fee:"))
    with pytest.raises(Rejected, match="Duplicate configuration key"):
        Config.load()

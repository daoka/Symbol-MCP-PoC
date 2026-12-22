import os
from unittest.mock import patch

import pytest
import yaml
from conftest import config_owners

from symbol_wallet import policy
from symbol_wallet.policy import Config, Rejected


@pytest.mark.parametrize("mode", [0o644, 0o444], ids=["H1-01", "H1-02"])
def test_safe_config(installed_config, config, mode):
    installed_config.chmod(mode)
    assert Config.load() == config


def replace_scalar(path, field, original, value):
    content = path.read_text()
    target = f"{field}: {original}\n"
    assert content.count(target) == 1
    path.write_text(content.replace(target, f"{field}: {value}\n"))


@pytest.mark.parametrize("field", ["max_transfer_amount", "max_fee"])
@pytest.mark.parametrize(
    "value,expected",
    [
        ("1", 1),
        ("10000000", 10_000_000),
        ("18446744073709551615", 2**64 - 1),
        ("!!int 123", 123),
    ],
)
def test_decimal_limit(installed_config, config, field, value, expected):
    replace_scalar(installed_config, field, getattr(config.policy, field), value)
    actual = getattr(Config.load().policy, field)
    assert type(actual) is int and actual == expected


@pytest.mark.parametrize("field", ["max_transfer_amount", "max_fee"])
@pytest.mark.parametrize(
    "value",
    [
        "18446744073709551616",
        "0",
        "-1",
        "+1",
        "01",
        "010000000",
        "000000",
        "0x989680",
        "0b101",
        "0o755",
        "1:00",
        "10_000_000",
        "10.000000",
        "1e7",
        "1.0e+7",
        ".nan",
        ".inf",
        "-.inf",
        "true",
        "false",
        "null",
        '"10000000"',
        "'10000000'",
        "１２３",
        "١٢٣",
        "1" * 21,
        pytest.param("9" * 5000, id="5000-digits"),
        "!!int 0x989680",
        '!!int "010"',
        '!!int "10000000"',
        "!!int １２３",
        "!!int [1]",
        "!!int private-marker",
    ],
)
def test_reject_ambiguous_limit(installed_config, config, field, value):
    assert Config.load() == config
    replace_scalar(installed_config, field, getattr(config.policy, field), value)
    with pytest.raises(Rejected) as error:
        Config.load()
    assert str(error.value) in (
        "Invalid configuration integer",
        "Cannot read or validate wallet configuration",
    )


@pytest.mark.parametrize("value", ["01", "+1", "0x1", '"1"', "2", "true"])
def test_reject_invalid_key_version(installed_config, config, value):
    assert Config.load() == config
    replace_scalar(installed_config, "key_version", 1, value)
    with pytest.raises(Rejected):
        Config.load()


def test_config_loader_isolation(installed_config, config):
    replace_scalar(installed_config, "key_name", config.vault.key_name, '"123"')
    loaded = Config.load()
    assert loaded.vault.key_name == "123" and loaded.vault.key_version == 1
    assert loaded.policy.allow_namespace_alias is False
    assert yaml.safe_load("010") == 8
    installed_config.write_text(installed_config.read_text() + "unknown: private-marker\n")
    with pytest.raises(Rejected, match="^Cannot read or validate wallet configuration$"):
        Config.load()


@pytest.mark.parametrize(
    ("file_uid", "file_mode", "directory_uid", "directory_mode"),
    [
        pytest.param(501, 0o644, 0, 0o755, id="H1-03"),
        pytest.param(501, 0o400, 0, 0o755, id="H1-04"),
        pytest.param(0, 0o664, 0, 0o755, id="H1-05"),
        pytest.param(0, 0o666, 0, 0o755, id="H1-06"),
        pytest.param(0, 0o644, 501, 0o755, id="H1-07"),
        pytest.param(0, 0o644, 0, 0o775, id="H1-08"),
        pytest.param(0, 0o644, 0, 0o757, id="H1-09"),
    ],
)
def test_reject_untrusted_permissions(config_path, file_uid, file_mode, directory_uid, directory_mode):
    config_path.chmod(file_mode)
    config_path.parent.chmod(directory_mode)
    with config_owners(config_path, directory_uid=directory_uid, file_uid=file_uid):
        with pytest.raises(Rejected, match="Unsafe configuration"):
            Config.load()


@pytest.mark.parametrize("directory", [False, True], ids=["H1-10", "H1-11"])
def test_reject_symlink_even_to_safe_target(installed_config, directory):
    entry = installed_config.parent if directory else installed_config
    target = entry.rename(entry.with_name("real"))
    entry.symlink_to(target)
    with pytest.raises(Rejected):
        Config.load()


def test_trusted_etc_prefix_may_be_symlink(installed_config, monkeypatch, tmp_path, config):
    alias = tmp_path / "etc-link"
    alias.symlink_to(installed_config.parent.parent)
    monkeypatch.setattr(policy, "CONFIG_PATH", alias / "symbol-wallet-mcp/config.yaml")
    assert Config.load() == config


@pytest.mark.parametrize("directory", [False, True], ids=["H1-12", "H1-13"])
def test_missing_config_does_not_fall_back(installed_config, tmp_path, monkeypatch, directory):
    monkeypatch.chdir(tmp_path)
    installed_config.rename(tmp_path / "config.yaml")
    if directory:
        installed_config.parent.rmdir()
    with pytest.raises(Rejected):
        Config.load()
    assert not installed_config.exists()


@pytest.mark.parametrize("kind", ["directory", "fifo"], ids=["H1-14-dir", "H1-14-fifo"])
def test_reject_special_file(config_path, kind, monkeypatch):
    config_path.unlink()
    if kind == "directory":
        config_path.mkdir()
    else:
        os.mkfifo(config_path)
        real_open = os.open

        def nonblocking_open(path, flags, **kwargs):
            if path == config_path.name:
                assert flags & os.O_NONBLOCK  # avoid hanging if this regresses
            return real_open(path, flags, **kwargs)

        monkeypatch.setattr(os, "open", nonblocking_open)
    with config_owners(config_path), pytest.raises(Rejected, match="Unsafe configuration file"):
        Config.load()


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"\xff", id="H1-15-decode"),
        pytest.param(b"private-marker: [", id="H1-16"),
        pytest.param(b"network: mainnet\nunknown: private-marker", id="H1-17"),
    ],
)
def test_reject_invalid_contents(installed_config, content):
    installed_config.write_bytes(content)
    with pytest.raises(Rejected, match="Cannot read or validate") as error:
        Config.load()
    assert "private-marker" not in str(error.value)


def test_read_error_closes_descriptors(installed_config, monkeypatch):
    descriptors = []
    real_open = os.open

    def track_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        descriptors.append(fd)
        return fd

    def fail_read(*args, **kwargs):
        raise OSError("private-marker")

    monkeypatch.setattr(os, "open", track_open)
    monkeypatch.setattr(os, "fdopen", fail_read)
    with pytest.raises(Rejected, match="Cannot read or validate"):
        Config.load()
    assert len(descriptors) == 2
    for fd in descriptors:
        with pytest.raises(OSError):
            os.fstat(fd)


def test_reads_verified_descriptor_after_path_replaced(installed_config, config):
    replacement = installed_config.with_name("replacement")
    replacement.write_text(installed_config.read_text().replace("10000000", "11000000"))
    inode = installed_config.stat().st_ino
    fstat = os.fstat

    def replace_after_inspection(fd):
        info = fstat(fd)
        if info.st_ino == inode and replacement.exists():
            replacement.replace(installed_config)
        return info

    with patch.object(os, "fstat", replace_after_inspection):
        assert Config.load() == config
    assert "11000000" in installed_config.read_text()

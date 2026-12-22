"""Build a test-only image with an explicit allowlist of build inputs. No host mounts."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml


@pytest.mark.skipif(os.getenv("RUN_OS_TESTS") != "1", reason="Requires disposable Linux container")
def test_linux_permissions_and_restart(config, tmp_path):
    shutil.copyfile("tests/integration/permissions.Dockerfile", tmp_path / "Dockerfile")
    for path in [
        "pyproject.toml",
        "uv.lock",
        "scripts/setup_wallet.py",
        "tests/conftest.py",
        "tests/os_permissions.py",
        *Path("src/symbol_wallet").glob("*.py"),
    ]:
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    (tmp_path / "test-config.yaml").write_text(yaml.safe_dump(config.model_dump(mode="json")))
    image = subprocess.check_output(["docker", "build", "-q", str(tmp_path)], text=True).strip()
    subprocess.run(["docker", "run", "--rm", "--network=none", "--cap-drop=ALL", image], check=True)

FROM python:3.11-bookworm
WORKDIR /app
RUN pip install --no-cache-dir uv==0.11.15
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project
COPY src/ src/
COPY scripts/setup_wallet.py scripts/
COPY tests/conftest.py tests/os_permissions.py tests/
COPY test-config.yaml ./
ENV PYTHONPATH=/app/src HOME=/home/wallet
RUN install -d -o root -m 0755 /etc/symbol-wallet-mcp && \
    install -d -o 10001 -m 0700 /home/wallet && \
    install -o root -m 0644 test-config.yaml /etc/symbol-wallet-mcp/config.yaml
USER 10001:10001
CMD [".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/os_permissions.py"]

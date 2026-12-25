"""Exercise real log handlers in isolation from pytest's logging configuration."""

import subprocess
import sys

import pytest
from dotenv import dotenv_values


@pytest.mark.parametrize("import_order", ["uvicorn-first", "app-first", "root-first"])
def test_rpc_urls_are_redacted_from_messages_and_tracebacks(import_order, tmp_path) -> None:
    env = {k: v for k, v in dotenv_values(".env.localnet", interpolate=False).items() if v}
    env.update(
        PYTHON_DOTENV_DISABLED="1",
        ACCOUNTING_STATE_DIR=str(tmp_path),
        ALCHEMY_API_KEY="synthetic-key",
        SAPPHIRE_RPC_URL="https://rpc.example.invalid/v2/synthetic-key",
    )
    result = subprocess.run(
        [sys.executable, "-", import_order],
        input="""
import logging
import os
import runpy
import sys
import uvicorn

# python -m src.main runs the module once before Uvicorn imports src.main:app.
if sys.argv[1] == "app-first":
    runpy.run_module("src.main")
elif sys.argv[1] == "root-first":
    logging.basicConfig()
uvicorn.Config("src.main:app", use_colors=False).load()

url = os.environ["SAPPHIRE_RPC_URL"]
try:
    raise RuntimeError(f"429 Too Many Requests: {url}")
except RuntimeError:
    logging.getLogger("src.services.sweep_engine").exception("Sweep failed on chain 1 at %s", url)
    logging.getLogger("uvicorn.error").exception("ASGI failure")
""",
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "synthetic-key" not in result.stderr + result.stdout
    assert "Sweep failed on chain 1 at <redacted-url>" in result.stderr
    assert "ASGI failure" in result.stderr
    assert result.stderr.count("Traceback (most recent call last)") == 2
    assert result.stderr.count("RuntimeError: 429 Too Many Requests: <redacted-url>") == 2

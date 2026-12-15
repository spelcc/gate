"""Use a process deadline because a stuck regex can hold the GIL."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from command_guard import GuardRequest, GuardService, normalize_command


def _heredoc(payload):
    return f"python - <<'PY'\ncontent = '{payload}'\nPY"


def _measure():
    guard = GuardService(provider="builtin")
    for label, unit in (("html", "</span>"), ("base64", "/A//"), ("separators", "//\\\\")):
        for size in (2800, 4096, 16384, 65536):
            payload = unit * (size // len(unit))
            if label == "separators":
                payload += "gitx"
            command = _heredoc(payload)
            assert normalize_command(command) == command
            start = time.perf_counter()
            result = guard.inspect(GuardRequest("run_command", {}, command))
            elapsed = time.perf_counter() - start
            print(label, len(payload), f"{elapsed * 1000:.2f} ms", flush=True)
            assert result.decision == "allow"
            assert elapsed < 1
            result = guard.inspect(GuardRequest("run_command", {}, command + "\n/usr//bin/rm -rf ./data"))
            assert result.rule_id == "filesystem.rm-recursive-force"


async def _check_mcp():
    from fastmcp import Client
    import mcp_gateway as gateway

    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    gateway.COMMAND_GUARD = GuardService(provider="builtin")
    inspect = gateway.COMMAND_GUARD.inspect

    def inspect_with_barrier(request):
        loop.call_soon_threadsafe(started.set)
        result = inspect(request)
        # Keep the inspection open until the concurrent MCP request returns.
        assert release.wait(5)
        return result

    def unexpected_execution(*args, **kwargs):
        raise AssertionError("Denied command reached the runner")

    gateway.COMMAND_GUARD.inspect = inspect_with_barrier
    gateway._run_command_blocking = gateway._run_command_queued = unexpected_execution
    command = _heredoc("</span>" * 600) + "\n/usr/bin/git reset --hard"
    async with Client(gateway.mcp) as client:
        pending = asyncio.create_task(client.call_tool("run_command", {"command": command}))
        try:
            await asyncio.wait_for(started.wait(), 5)
            assert await asyncio.wait_for(client.ping(), 2)
            assert not pending.done()
        finally:
            release.set()
        response = await pending
        assert response.data["status"] == "denied"
        assert response.data["rule"] == "git.reset-hard"
        assert await client.ping()


def _run_isolated(case, tmp_path, timeout):
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [sys.executable, __file__, case],
        cwd=root,
        env={
            **os.environ,
            "PYTHONPATH": str(root / "src"),
            "MCP_CONFIG_ROOT": str(tmp_path / "config"),
            "MCP_DATA_ROOT": str(tmp_path / "data"),
            "MCP_LOG_ROOT": str(tmp_path / "logs"),
            "MCP_SERVERS_CONFIG": str(tmp_path / "config" / "mcp.json"),
        },
        timeout=timeout,
        check=True,
    )


def test_guard_payload_scaling(tmp_path):
    _run_isolated("measure", tmp_path, 8)


def test_mcp_responds_during_guard_inspection(tmp_path):
    _run_isolated("mcp", tmp_path, 25)


if __name__ == "__main__":
    if sys.argv[1] == "measure":
        _measure()
    else:
        asyncio.run(_check_mcp())

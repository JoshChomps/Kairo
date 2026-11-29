"""Tests for the Rust stdio lazy-start launcher (`kairo-shim`)."""

from __future__ import annotations

import importlib.util
import json
import queue
import subprocess
import sys
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPOSITORY = Path(__file__).resolve().parent.parent.parent
_BUILD_PATH = REPOSITORY / "packaging" / "mcpb" / "build.py"


def _load_build_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("kairo_mcpb_build", _BUILD_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_BUILD_MOD = _load_build_module()


@pytest.fixture(scope="module")
def shim_exe() -> Path:
    """Path to the compiled release ``kairo-shim`` binary."""
    path: Path = _BUILD_MOD.ensure_shim_binary()
    return path


def _make_manifest(
    *,
    lazy_tools: bool = False,
    idle_timeout_s: int = 600,
    backend_command: str,
    backend_args: list[str],
    backend_cwd: Path,
) -> dict[str, Any]:
    manifest: dict[str, Any] = _BUILD_MOD.shim_manifest(
        lazy_tools=lazy_tools,
        idle_timeout_s=idle_timeout_s,
        backend_command=backend_command,
        backend_cwd=str(backend_cwd),
    )
    manifest["backend"]["args"] = backend_args
    return manifest


class _StdioClient:
    """Line-delimited JSON-RPC client for driving a subprocess over stdio."""

    def __init__(self, proc: subprocess.Popen[str]) -> None:
        self.proc = proc
        self._next_id = 1
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                self._lines.put(line)
        finally:
            self._lines.put(None)

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        assert self.proc.stdin is not None
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        assert self.proc.stdin is not None
        req_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

        notifications: list[dict[str, Any]] = []
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stderr = self.proc.stderr.read() if self.proc.stderr else ""
                raise TimeoutError(
                    f"timed out waiting for reply to {method} (id={req_id}); "
                    f"stderr={stderr!r}"
                )
            raw = self._lines.get(timeout=remaining)
            if raw is None:
                stderr = self.proc.stderr.read() if self.proc.stderr else ""
                raise RuntimeError(
                    f"shim closed stdout waiting for {method} (id={req_id}); "
                    f"stderr={stderr!r}"
                )
            stripped = raw.strip()
            if not stripped:
                continue
            msg: dict[str, Any] = json.loads(stripped)
            if msg.get("id") == req_id:
                return msg, notifications
            notifications.append(msg)


@contextmanager
def _run_shim(shim: Path, *args: str) -> Generator[_StdioClient]:
    proc = subprocess.Popen(
        [str(shim), *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )
    client = _StdioClient(proc)
    try:
        yield client
    finally:
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _write_backend_wrapper(folder: Path) -> Path:
    wrapper = folder / "backend_wrapper.py"
    wrapper.write_text(
        "import os\n"
        "import sys\n"
        "from pathlib import Path\n\n"
        "start_log = Path(sys.argv[1])\n"
        "exit_log = Path(sys.argv[2])\n"
        "with start_log.open('a', encoding='utf-8') as fh:\n"
        "    fh.write(f'{os.getpid()}\\n')\n"
        "sys.argv = [sys.argv[0], *sys.argv[3:]]\n"
        "from kairo.cli import main\n\n"
        "try:\n"
        "    raise SystemExit(main())\n"
        "finally:\n"
        "    with exit_log.open('a', encoding='utf-8') as fh:\n"
        "        fh.write(f'{os.getpid()}\\n')\n",
        encoding="utf-8",
    )
    return wrapper


def _wait_for_lines(path: Path, count: int, timeout: float = 4.0) -> list[str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln]
            if len(lines) >= count:
                return lines
        time.sleep(0.05)
    existing = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    raise TimeoutError(
        f"expected {count} lines in {path}, got {len(existing)}: {existing!r}"
    )


def test_shim_answers_handshake_and_lists_without_spawning_backend(
    shim_exe: Path, tmp_path: Path
) -> None:
    sentinel = tmp_path / "sentinel.py"
    marker = tmp_path / "spawned.txt"
    sentinel.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('yes')\n",
        encoding="utf-8",
    )
    manifest_path = tmp_path / "shim-manifest.json"
    manifest_path.write_text(
        json.dumps(
            _make_manifest(
                backend_command=sys.executable,
                backend_args=[str(sentinel)],
                backend_cwd=tmp_path,
            )
        ),
        encoding="utf-8",
    )

    with _run_shim(
        shim_exe, "--manifest", str(manifest_path), "--tier", "write"
    ) as client:
        init_resp, _ = client.request(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        )
        result = init_resp["result"]
        assert result["protocolVersion"] == "2025-11-25"
        assert result["serverInfo"]["name"] == "kairo"
        assert result["capabilities"]["tools"]["listChanged"] is True
        assert "design (apply" in result["instructions"]

        client.notify("notifications/initialized")

        ping_resp, _ = client.request("ping")
        assert ping_resp["result"] == {}

        tools_resp, _ = client.request("tools/list")
        names = {t["name"] for t in tools_resp["result"]["tools"]}
        assert names == {
            "project",
            "library",
            "parts",
            "server",
            "calc",
            "analyze",
            "design",
            "schematic",
            "board",
        }

        prompts_resp, _ = client.request("prompts/list")
        assert [p["name"] for p in prompts_resp["result"]["prompts"]] == ["go"]

        resources_resp, _ = client.request("resources/list")
        assert resources_resp["result"] == {"resources": []}

    assert not marker.exists()


def test_shim_lazy_spawns_idle_shuts_down_and_respawns(
    shim_exe: Path, tmp_path: Path
) -> None:
    wrapper = _write_backend_wrapper(tmp_path)
    start_log = tmp_path / "starts.log"
    exit_log = tmp_path / "exits.log"
    work_root = tmp_path / "projects"
    work_root.mkdir()
    cache_dir = tmp_path / "cache"
    manifest_path = tmp_path / "shim-manifest.json"
    manifest_path.write_text(
        json.dumps(
            _make_manifest(
                backend_command=sys.executable,
                backend_args=[str(wrapper), str(start_log), str(exit_log)],
                backend_cwd=tmp_path,
            )
        ),
        encoding="utf-8",
    )

    with _run_shim(
        shim_exe,
        "--manifest",
        str(manifest_path),
        "--idle-timeout",
        "1",
        "--tier",
        "read",
        "--allowed-root",
        str(work_root),
        "--cache-dir",
        str(cache_dir),
    ) as client:
        client.request(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        )
        client.notify("notifications/initialized")
        client.request("tools/list")
        assert not start_log.exists()

        info_resp, _ = client.request(
            "tools/call", {"name": "server", "arguments": {"action": "info"}}
        )
        info_result = info_resp["result"]
        assert not info_result.get("isError")
        assert "version" in info_result["structuredContent"]

        starts_1 = _wait_for_lines(start_log, 1)
        assert len(starts_1) == 1
        exits_1 = _wait_for_lines(exit_log, 1, timeout=4.0)
        assert exits_1 == starts_1

        list_resp, _ = client.request(
            "tools/call", {"name": "project", "arguments": {"action": "list"}}
        )
        list_result = list_resp["result"]
        assert not list_result.get("isError")
        assert list_result["structuredContent"]["projects"] == []

        starts_2 = _wait_for_lines(start_log, 2)
        assert len(starts_2) == 2
        assert starts_2[0] != starts_2[1]

    exits_2 = _wait_for_lines(exit_log, 2, timeout=4.0)
    assert len(exits_2) == 2


def test_shim_lazy_tools_reveals_and_survives_idle_shutdown(
    shim_exe: Path, tmp_path: Path
) -> None:
    wrapper = _write_backend_wrapper(tmp_path)
    start_log = tmp_path / "starts.log"
    exit_log = tmp_path / "exits.log"
    work_root = tmp_path / "projects"
    work_root.mkdir()
    cache_dir = tmp_path / "cache"
    manifest_path = tmp_path / "shim-manifest.json"
    manifest_path.write_text(
        json.dumps(
            _make_manifest(
                lazy_tools=True,
                backend_command=sys.executable,
                backend_args=[str(wrapper), str(start_log), str(exit_log)],
                backend_cwd=tmp_path,
            )
        ),
        encoding="utf-8",
    )

    with _run_shim(
        shim_exe,
        "--manifest",
        str(manifest_path),
        "--lazy-tools",
        "--idle-timeout",
        "1",
        "--tier",
        "read",
        "--allowed-root",
        str(work_root),
        "--cache-dir",
        str(cache_dir),
    ) as client:
        init_resp, _ = client.request(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        )
        assert "kairo_start" in init_resp["result"]["instructions"]
        client.notify("notifications/initialized")

        before_resp, _ = client.request("tools/list")
        assert [t["name"] for t in before_resp["result"]["tools"]] == ["kairo_start"]
        assert not start_log.exists()

        start_resp, notes = client.request(
            "tools/call",
            {"name": "kairo_start", "arguments": {"reason": "check a divider"}},
        )
        start_result = start_resp["result"]
        assert not start_result.get("isError")
        assert start_result["structuredContent"]["started"] is True
        assert any(n.get("method") == "notifications/tools/list_changed" for n in notes)

        after_resp, _ = client.request("tools/list")
        assert sorted(t["name"] for t in after_resp["result"]["tools"]) == [
            "kairo_start",
            "library",
            "parts",
            "project",
            "server",
        ]

        starts_1 = _wait_for_lines(start_log, 1)
        exits_1 = _wait_for_lines(exit_log, 1, timeout=4.0)
        assert exits_1 == starts_1

        sleeping_resp, _ = client.request("tools/list")
        assert sorted(t["name"] for t in sleeping_resp["result"]["tools"]) == [
            "library",
            "parts",
            "project",
            "server",
        ]
        assert len(start_log.read_text(encoding="utf-8").splitlines()) == 1

        proj_resp, _ = client.request(
            "tools/call", {"name": "project", "arguments": {"action": "list"}}
        )
        proj_result = proj_resp["result"]
        assert not proj_result.get("isError")
        assert proj_result["structuredContent"]["projects"] == []

        starts_2 = _wait_for_lines(start_log, 2)
        assert starts_2[0] != starts_2[1]

    _wait_for_lines(exit_log, 2, timeout=4.0)


def test_standalone_build_discovers_manifest_beside_binary(tmp_path: Path) -> None:
    standalone_dir = tmp_path / "standalone"
    shim_bin: Path = _BUILD_MOD.build_standalone(standalone_dir)
    assert shim_bin.is_file()
    assert (standalone_dir / "shim-manifest.json").is_file()

    with _run_shim(shim_bin, "--tier", "write") as client:
        init_resp, _ = client.request(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        )
        assert init_resp["result"]["serverInfo"]["name"] == "kairo"
        client.notify("notifications/initialized")

        tools_resp, _ = client.request("tools/list")
        assert len(tools_resp["result"]["tools"]) == 9

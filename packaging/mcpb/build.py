"""Build a Claude Desktop extension for Kairo.

Two kinds, from the repository root:

- **portable** (``--wheels dist/wheels``): the extension carries Kairo's
  wheels for each platform and a launcher for Windows and one for macOS
  and Linux, which run Kairo with ``uvx`` from those wheels. It works on
  any computer with uv installed; nothing else is needed but KiCad.
- **local** (no ``--wheels``): packages ``kairo-shim.exe`` and a cached
  ``shim-manifest.json`` pointing at this checkout's virtual environment
  so MCP initialization and tool discovery finish instantly without
  spawning Python until a tool or prompt is invoked.

::

    uv run python packaging/mcpb/build.py --wheels dist/wheels

Install ``dist/kairo.mcpb`` from Claude Desktop's Settings, Extensions,
Advanced settings, Install Extension. Its icon, a zener diode, is
``icon.png`` beside this file.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.types import LATEST_PROTOCOL_VERSION

from kairo import TIERS, __version__, protocol
from kairo.server import TOOL_DOCS, Settings, build_server

HERE = Path(__file__).resolve().parent
REPOSITORY = HERE.parent.parent
SHIM_CRATE = REPOSITORY / "rust" / "kairo_shim"


def _shim_exe_name() -> str:
    return "kairo-shim.exe" if sys.platform == "win32" else "kairo-shim"


def ensure_shim_binary() -> Path:
    """Build ``kairo-shim`` in release mode when missing or stale.

    Returns:
        Path to the compiled release executable.

    Raises:
        FileNotFoundError: If ``cargo`` is not on the path or the built
            executable is still missing after building.
    """
    binary = SHIM_CRATE / "target" / "release" / _shim_exe_name()
    sources = [SHIM_CRATE / "Cargo.toml", *sorted((SHIM_CRATE / "src").glob("*.rs"))]
    if binary.is_file() and sources:
        newest_src = max(path.stat().st_mtime_ns for path in sources)
        if binary.stat().st_mtime_ns >= newest_src:
            return binary
    cargo = shutil.which("cargo")
    if cargo is None:
        raise FileNotFoundError("cargo is not on the path")
    subprocess.run([cargo, "build", "--release"], cwd=SHIM_CRATE, check=True)
    if not binary.is_file():
        raise FileNotFoundError(f"built shim binary not found at {binary}")
    return binary


async def _collect_tier_lists(
    full_server: MCPServer, lazy_server: MCPServer
) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
    full_tools = await full_server.list_tools()
    lazy_tools = await lazy_server.list_tools()
    prompts = await full_server.list_prompts()
    return (
        [t.model_dump(by_alias=True, exclude_none=True) for t in full_tools],
        [t.model_dump(by_alias=True, exclude_none=True) for t in lazy_tools],
        [p.model_dump(by_alias=True, exclude_none=True) for p in prompts],
    )


def shim_manifest(
    fixed: tuple[tuple[str, str], ...] = (),
    lazy_tools: bool = False,
    idle_timeout_s: int = 600,
    backend_command: str | None = None,
    backend_cwd: str | None = None,
) -> dict[str, object]:
    """Generate the cached manifest read by ``kairo-shim``.

    Args:
        fixed: Server options and their values forwarded before client args.
        lazy_tools: Whether the shim should start clients with only
            ``kairo_start`` until activated.
        idle_timeout_s: Seconds of inactivity after which the shim shuts down
            the Python backend process (0 disables idle shutdown).
        backend_command: Override the executable spawned for the backend.
        backend_cwd: Override the working directory of the backend process.

    Returns:
        JSON-serializable ``shim-manifest.json`` data covering all tiers.
    """
    venv_python = (
        REPOSITORY
        / ".venv"
        / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    )
    command = backend_command or (
        str(venv_python) if venv_python.is_file() else sys.executable
    )
    cwd = backend_cwd if backend_cwd is not None else str(REPOSITORY)
    flat_fixed = [part for pair in fixed for part in pair]

    tiers_data: dict[str, object] = {}
    for tier in TIERS:
        full_server = build_server(
            Settings(
                allowed_roots=(REPOSITORY,),
                cache_dir=REPOSITORY,
                tier=tier,
                lazy_tools=False,
            )
        )
        lazy_server = build_server(
            Settings(
                allowed_roots=(REPOSITORY,),
                cache_dir=REPOSITORY,
                tier=tier,
                lazy_tools=True,
            )
        )
        tools, lazy_list, prompts = asyncio.run(
            _collect_tier_lists(full_server, lazy_server)
        )
        tiers_data[tier] = {
            "instructions": protocol.instructions(tier),
            "lazy_instructions": protocol.lazy_instructions(),
            "tools": tools,
            "lazy_tools": lazy_list,
            "prompts": prompts,
        }

    return {
        "version": __version__,
        "protocol_version": str(LATEST_PROTOCOL_VERSION),
        "lazy_tools": lazy_tools,
        "idle_timeout_s": idle_timeout_s,
        "backend": {
            "command": command,
            "args": ["-m", "kairo", *flat_fixed],
            "cwd": cwd,
        },
        "tiers": tiers_data,
    }


def manifest(default_root: str | None, portable: bool = False) -> dict[str, object]:
    """The extension's manifest, in the format Claude Desktop reads.

    Args:
        default_root: The folder offered as the projects folder, if any.
        portable: True for the extension that carries the wheels and runs on
            Windows, macOS and Linux; False for this checkout's.

    Returns:
        The manifest as JSON-ready data.
    """
    folder: dict[str, object] = {
        "type": "directory",
        "title": "KiCad projects folder",
        "description": "The folder Kairo may read KiCad projects under.",
        "required": True,
    }
    if default_root:
        folder["default"] = default_root
    arguments = [
        "--allowed-root",
        "${user_config.allowed_root}",
        "--tier",
        "${user_config.tier}",
    ]
    # Distributor keys reach Kairo as environment values; one left blank
    # is read as not set up.
    environment = {
        "MOUSER_API_KEY": "${user_config.mouser_api_key}",
        "DIGIKEY_CLIENT_ID": "${user_config.digikey_client_id}",
        "DIGIKEY_CLIENT_SECRET": "${user_config.digikey_client_secret}",
    }
    if portable:
        # The shell runs the launcher, so it needs no executable bit kept.
        server: dict[str, object] = {
            "type": "binary",
            "entry_point": "launch.sh",
            "mcp_config": {
                "command": "/bin/sh",
                "args": ["${__dirname}/launch.sh", *arguments],
                "env": environment,
                "platform_overrides": {
                    "win32": {
                        "command": "${__dirname}/launch.cmd",
                        "args": arguments,
                    }
                },
            },
        }
        platforms = ["win32", "darwin", "linux"]
    else:
        shim = _shim_exe_name()
        server = {
            "type": "binary",
            "entry_point": shim,
            "mcp_config": {
                "command": f"${{__dirname}}/{shim}",
                "args": arguments,
                "env": environment,
            },
        }
        platforms = [sys.platform]
    return {
        "manifest_version": "0.2",
        "name": "kairo",
        "display_name": "Kairo",
        "version": __version__,
        "description": (
            "Design and check KiCad circuits, every number from a sourced "
            "formula or a simulation."
        ),
        "author": {"name": "The Kairo Authors"},
        "license": "AGPL-3.0-only",
        "icon": "icon.png",
        "server": server,
        "tools": [
            {"name": name, "description": doc.what} for name, doc in TOOL_DOCS.items()
        ],
        "user_config": {
            "allowed_root": folder,
            "tier": {
                "type": "string",
                "title": "Tier",
                "description": (
                    "read (look only), propose (also checks and calculations "
                    "that write nothing) or write (also building and changing "
                    "projects)"
                ),
                "required": True,
                "default": "read",
            },
            "mouser_api_key": {
                "type": "string",
                "title": "Mouser API key (optional)",
                "description": (
                    "For live stock, price and lifecycle in parts lookup. A "
                    "free key from Mouser's API hub."
                ),
                "sensitive": True,
                "required": False,
                "default": "",
            },
            "digikey_client_id": {
                "type": "string",
                "title": "DigiKey client ID (optional)",
                "description": (
                    "With the secret below, for live stock, price and "
                    "lifecycle. An application at developer.digikey.com."
                ),
                "sensitive": True,
                "required": False,
                "default": "",
            },
            "digikey_client_secret": {
                "type": "string",
                "title": "DigiKey client secret (optional)",
                "description": "The secret of the same DigiKey application.",
                "sensitive": True,
                "required": False,
                "default": "",
            },
        },
        "compatibility": {"platforms": platforms},
    }


#: Where uv's installer and package managers put uv, for a launcher started
#: by Claude Desktop, which on macOS does not get the shell's PATH.
_UV_PLACES = (
    "$HOME/.local/bin",
    "$HOME/.cargo/bin",
    "/opt/homebrew/bin",
    "/usr/local/bin",
)


def portable_launchers() -> tuple[str, str]:
    """The Windows and the macOS and Linux launchers of the portable extension.

    Each runs Kairo with ``uvx`` from the wheel beside it for its own
    platform, named by file so that no package of the same name on an
    index can stand in for it; the dependencies come from PyPI. It passes
    the folder it was unpacked in so ``server_info`` can compare the
    extension with the build.

    Returns:
        ``launch.cmd`` and ``launch.sh``, as text.
    """
    windows = (
        "@echo off\r\n"
        'set "PATH=%USERPROFILE%\\.local\\bin;%USERPROFILE%\\.cargo\\bin;%PATH%"\r\n'
        'for %%W in ("%~dp0wheels\\*win_amd64.whl") do set "WHEEL=%%~W"\r\n'
        'uvx --from "%WHEEL%" kairo --bundle-dir "%~dp0." %*\r\n'
    )
    unix = (
        "#!/bin/sh\n"
        f'PATH="{":".join(_UV_PLACES)}:$PATH"\n'
        'here="$(cd "$(dirname "$0")" && pwd)"\n'
        'case "$(uname -s)-$(uname -m)" in\n'
        '  Darwin-arm64) pick="*macosx*arm64.whl" ;;\n'
        '  Darwin-*) pick="*macosx*x86_64.whl" ;;\n'
        '  Linux-aarch64|Linux-arm64) pick="*manylinux*aarch64.whl" ;;\n'
        '  *) pick="*manylinux*x86_64.whl" ;;\n'
        "esac\n"
        'for wheel in "$here"/wheels/$pick; do :; done\n'
        'exec uvx --from "$wheel" kairo --bundle-dir "$here" "$@"\n'
    )
    return windows, unix


def build(
    output: Path,
    default_root: str | None,
    fixed: tuple[tuple[str, str], ...] = (),
    wheels: Path | None = None,
    lazy_tools: bool = False,
    idle_timeout_s: int = 600,
) -> Path:
    """Write the extension file.

    Args:
        output: Where to write it.
        default_root: The folder offered as the projects folder, if any.
        fixed: Server options and their values to put in the launcher,
            such as ``("--ngspice", "C:/ngspice/bin/ngspice_con.exe")``.
            They are this machine's paths, so they belong with the
            launcher and not among the settings a user fills in.
        wheels: A folder of Kairo's wheels, to make the portable extension
            that carries them; none for this checkout's.
        lazy_tools: Whether the local bundle starts with only
            ``kairo_start`` until activated.
        idle_timeout_s: Inactivity seconds before the local shim shuts down
            the Python backend process (0 disables idle shutdown).

    Returns:
        The file written.

    Raises:
        FileNotFoundError: If ``wheels`` holds no wheel, or ``cargo`` is
            not on the path when building the shim.
    """
    output.parent.mkdir(parents=True, exist_ok=True)
    if wheels is not None:
        found = sorted(wheels.glob("kairo_eda-*.whl"))
        if not found:
            raise FileNotFoundError(f"no kairo_eda wheel in {wheels}")
        windows, unix = portable_launchers()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr(
                "manifest.json",
                json.dumps(manifest(default_root, portable=True), indent=2),
            )
            bundle.writestr("launch.cmd", windows)
            bundle.writestr("launch.sh", unix)
            bundle.write(HERE / "icon.png", "icon.png")
            for wheel in found:
                bundle.write(wheel, f"wheels/{wheel.name}")
        return output
    shim_exe = ensure_shim_binary()
    cached = shim_manifest(fixed, lazy_tools=lazy_tools, idle_timeout_s=idle_timeout_s)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("manifest.json", json.dumps(manifest(default_root), indent=2))
        bundle.writestr("shim-manifest.json", json.dumps(cached, indent=2))
        bundle.write(shim_exe, _shim_exe_name())
        bundle.write(HERE / "icon.png", "icon.png")
    return output


def build_standalone(
    directory: Path,
    fixed: tuple[tuple[str, str], ...] = (),
    lazy_tools: bool = False,
    idle_timeout_s: int = 600,
) -> Path:
    """Write the standalone shim executable and ``shim-manifest.json``.

    Args:
        directory: Folder where the binary and manifest are written.
        fixed: Server options and their values forwarded before client args.
        lazy_tools: Whether the shim should start clients with only
            ``kairo_start`` until activated.
        idle_timeout_s: Seconds of inactivity before the shim shuts down the
            Python backend process (0 disables idle shutdown).

    Returns:
        Path to the copied shim executable.
    """
    directory.mkdir(parents=True, exist_ok=True)
    shim_src = ensure_shim_binary()
    shim_dst = directory / _shim_exe_name()
    if not shim_dst.is_file() or shim_dst.read_bytes() != shim_src.read_bytes():
        try:
            shutil.copy2(shim_src, shim_dst)
        except PermissionError:
            backup = (
                REPOSITORY
                / "rust"
                / "kairo_shim"
                / "target"
                / f"{_shim_exe_name()}.old.{time.time_ns()}"
            )
            backup.parent.mkdir(parents=True, exist_ok=True)
            try:
                shim_dst.replace(backup)
                shutil.copy2(shim_src, shim_dst)
            except OSError as exc:
                print(
                    f"warning: could not overwrite {shim_dst} ({exc}); "
                    "refreshing manifest only",
                    file=sys.stderr,
                )
    cached = shim_manifest(fixed, lazy_tools=lazy_tools, idle_timeout_s=idle_timeout_s)
    (directory / "shim-manifest.json").write_text(
        json.dumps(cached, indent=2), encoding="utf-8"
    )
    return shim_dst


def main() -> None:
    """Build ``dist/kairo.mcpb`` or a standalone shim folder."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--default-root", help="folder offered as the projects folder")
    parser.add_argument(
        "--output", type=Path, default=REPOSITORY / "dist" / "kairo.mcpb"
    )
    parser.add_argument(
        "--standalone-dir",
        type=Path,
        help="folder to write the standalone shim binary and shim-manifest.json",
    )
    parser.add_argument("--ngspice", help="path of ngspice, for simulate")
    parser.add_argument("--xyce", help="path of Xyce, for simulate")
    parser.add_argument("--models-dir", help="folder of registered maker models")
    parser.add_argument(
        "--wheels",
        type=Path,
        help="folder of Kairo's wheels: build the portable extension",
    )
    parser.add_argument(
        "--lazy-tools",
        action="store_true",
        help="start with only kairo_start until a circuit task starts",
    )
    parser.add_argument(
        "--idle-timeout",
        type=int,
        default=600,
        help="seconds of inactivity before the local shim exits Python (0 disables)",
    )
    args = parser.parse_args()
    fixed = tuple(
        (name, value)
        for name, value in (
            ("--ngspice", args.ngspice),
            ("--xyce", args.xyce),
            ("--models-dir", args.models_dir),
        )
        if value
    )
    if args.standalone_dir is not None:
        print(
            build_standalone(
                args.standalone_dir,
                fixed,
                lazy_tools=args.lazy_tools,
                idle_timeout_s=args.idle_timeout,
            )
        )
        return
    print(
        build(
            args.output,
            args.default_root,
            fixed,
            args.wheels,
            lazy_tools=args.lazy_tools,
            idle_timeout_s=args.idle_timeout,
        )
    )


if __name__ == "__main__":
    main()

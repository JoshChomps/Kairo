"""The kinds dictionary's KiCad names, each found in KiCad's installed libraries.

This is what lets the dictionary call its KiCad mapping tested. A tool
with no such test stays ``planned``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kairo.ir.kinds import kinds
from kairo.kicad.cli import KicadCli
from kairo.library import Library, LibraryIndex, install_variables, read_library_table
from kairo.library.tables import Kind

pytestmark = pytest.mark.kicad


def _wanted() -> tuple[set[str], set[str]]:
    symbols = {k.symbol for k in kinds().values() if k.symbol is not None}
    footprints = {fp for k in kinds().values() for fp in k.footprints.values()}
    return symbols, footprints


@pytest.fixture(scope="module")
def index(kicad_cli_path: Path, kicad_demos: Path) -> LibraryIndex:
    share = kicad_demos.parent
    version = KicadCli((str(kicad_cli_path),)).version()
    assert version is not None
    variables = install_variables(share, version.major, {})
    symbols, footprints = _wanted()
    libraries: list[Library] = []
    tables: tuple[tuple[Kind, str, set[str]], ...] = (
        ("symbol", "sym-lib-table", {s.split(":")[0] for s in symbols}),
        ("footprint", "fp-lib-table", {f.split(":")[0] for f in footprints}),
    )
    for kind, table, wanted in tables:
        found, problems = read_library_table(
            share / "template" / table, kind, variables
        )
        assert problems == []
        libraries += [library for library in found if library.nickname in wanted]
    built = LibraryIndex()
    assert not built.update(libraries).problems
    return built


def test_every_kicad_symbol_in_the_dictionary_exists(index: LibraryIndex) -> None:
    symbols, _ = _wanted()
    assert sorted(s for s in symbols if index.symbol(s) is None) == []


def test_every_kicad_footprint_in_the_dictionary_exists(index: LibraryIndex) -> None:
    _, footprints = _wanted()
    assert sorted(f for f in footprints if index.footprint(f) is None) == []

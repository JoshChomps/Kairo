# Documentation and Repository Map

This page indexes Kairo's engineering documentation and maps the repository so
contributors and users can find every module, workflow, and specification in one
place.

## Guides and Architecture

| Document | Contents |
|---|---|
| [Getting started](getting-started.md) | Requirements, installation, MCP client setup, CLI flags, tool tiers, parts catalogue, datasheet reading, simulation |
| [Engineering guide](engineering.md) | Design principles, designer-ordered workflow, evidence-driven evaluation, guardrails, refusal rules |
| [Board layout](board-layout.md) | `board` tool pipeline, placement constraints, pours, fanout, DRC summary |
| [Router design](router-design.md) | Clean-room PCB autorouter architecture and algorithms |
| [Router log](router-log.md) | Frozen routing cases, order of merit, and measured router ledger |
| [Text placement](text-placement.md) | Schematic label/refdes candidate generation, cost model, and solver benchmark |
| [Research](research.md) | Prior art, referenced projects, and attributed ideas |
| [Development](development.md) | Local checks, Rust hot loops, docstring/comment conventions, testing rules |
| [Design decisions](assumptions.md) | Recorded implementation choices and how to reverse each |
| [Changelog](changelog.md) | Release and unreleased change history |
| [API reference](reference/index.md) | Auto-generated reference for CLI, IR/text schema, KiCad, library, simulation, and text placement |

## Repository Layout

| Path | Role |
|---|---|
| `src/kairo/` | Core Python package (`server.py`, `cli.py`, `protocol.py`, `design_tools.py`, `refusal.py`, `guard.py`) |
| `src/kairo/ir/` | Circuit intermediate representation (Pydantic models, patch ops, JSON schema, compact text format) |
| `src/kairo/library/` | KiCad `.kicad_sym` / `.kicad_mod` SQLite indexer, symbol embedding, and pin resolution |
| `src/kairo/parts/` | Offline parts catalogue (`kairo.parts.catalogue`), datasheet PDF fetcher/table reader, per-MPN store |
| `src/kairo/calc/` | Unit-checked electrical formulas, interval bounds, worst-case corner search, topology comparison |
| `src/kairo/power/` | Power-tree builder and rail current budget analysis |
| `src/kairo/verify/` | Layered verifier (`L0` syntax through `L5` electrical) and netlist review rules |
| `src/kairo/kicad/` | Lossless S-expression CST parser/printer, `kicad-cli` runner, schematic writer/editor, transactional backups |
| `src/kairo/spice/` | Netlist generator, ngspice/Xyce runners, raw-file reader, nodal cross-check, Monte Carlo, loop gain |
| `src/kairo/accuracy/` | Accuracy blocks and `accuracy-report.md` generator |
| `src/kairo/text_placement/` | Schematic text placement solvers and calibrated KiCad extent model |
| `src/kairo/pcb/` | Board placement, pours, fanout, silkscreen, JLCPCB exports, DRC summary, and `autoroute/` |
| `rust/kairo_fast/` | PyO3 compiled hot loops for autorouter A*, grazing checks, and schematic text annealing |
| `rust/kairo_shim/` | Zero-dependency stdio MCP launcher (`kairo-shim`) with cached manifest responses and idle shutdown |
| `packaging/mcpb/` | Desktop extension (`.mcpb`) builder for portable wheel bundles and local shim installs |
| `evals/` | Reference designs, simulator accuracy circuits, routing cases/benchmarks, and text-placement benchmark |
| `tests/` | Unit (`tests/unit/`), integration (`tests/integration/`), golden, and KiCad/SPICE fixtures |
| `.github/workflows/` | CI matrix (`ci.yml`) and multi-platform wheel/extension release workflow (`release.yml`) |

# Kairo

An MCP server that turns a described circuit into a checked KiCad project.
Every voltage and current is worked out twice, by formulas with cited
sources and by simulation (ngspice and Xyce), and anything that could not
be checked is marked unverified instead of guessed.

Kairo gives a model in any MCP client the tools to design and check
electronics without making numbers up:

- **Designs from a description.** Pins come only from the KiCad libraries,
  never from memory; each build is checked by KiCad's own netlist and
  electrical rules check before anything is written.
- **Numbers with sources.** Every value comes from a formula with a cited
  source and its worst case over the parts' tolerances; each requirement is
  pass, fail or unverified, with what would settle it.
- **Simulation in two engines.** ngspice and Xyce, judged at the worst case;
  Monte Carlo is a report and never decides.
- **Schematics you drew.** Read any KiCad project, including parts from
  its own libraries and values written like `10uF_25V_X5R`, check it
  against the facts you state, simulate parts of it, and change values or
  parts with KiCad confirming nothing else moved.
- **Real parts.** Resistors, capacitors, inductors, LEDs and regulators
  from a parts catalogue of 1.7 million JLCPCB and LCSC parts, each with
  its KiCad symbol and footprint. For any part number, or a pasted Mouser,
  DigiKey, LCSC or JLCPCB link: the installed symbol and footprint that fit
  it and, with your own Mouser or DigiKey keys, live stock, price and
  lifecycle. An LCSC code that names a different part than the drawing's
  part number is caught.
- **Your own parts first.** Import a CSV of what you have, a stock sheet or
  a distributor's order: each row is matched or flagged with the reason, and
  Kairo offers your parts before ones to buy.
- **Parts checked against their datasheets.** A design's figures and pins are
  read back from the part's own datasheet: proven, with the page; wrong,
  which stops the build; or flagged as unproven, with the reason.
- **Boards.** Placement by block and edge, pours, Kairo's own router, and
  KiCad's DRC against net classes and voltage spacing, with fab files.
- **A review, with the plan and again once built.** Faults and suggestions,
  each with its source: rails with no decoupling, switches bypassed by a
  body diode, floating inputs, crossed UARTs, USB-C ports with no CC
  resistors, two chips at one I2C address, feedback dividers that miss
  their rail; field wiring with no ESD clamp or idle pull, signals between
  supply domains with no pull, supply inlets with no reverse-polarity
  protection; pins back-powered while their own supply is off, TVS
  stand-off below the net's highest voltage, and logic levels that do not
  meet.

## What you need

- [uv](https://docs.astral.sh/uv/getting-started/installation/), which
  installs Python 3.12 or newer and every package Kairo uses.
- [Rust](https://rustup.rs/), which builds Kairo's compiled loops.
- [KiCad](https://www.kicad.org/download/) 10. Open it once after
  installing and keep the default library tables when it asks; until then
  KiCad's own checks cannot find any part's library and Kairo writes
  nothing.
- For simulation, [ngspice](https://ngspice.sourceforge.io/) 47 or newer
  and, for a second opinion, [Xyce](https://xyce.sandia.gov/) 7.10.

Kairo runs on Windows, macOS and Linux. It finds `kicad-cli` from the
`KAIRO_KICAD_CLI` environment variable, then `PATH`, then (on Windows) the
install KiCad recorded; give `--kicad-cli` for a Flatpak KiCad.

## Build

From a clone of this repository:

```bash
uv sync                 # builds Kairo with its compiled loops
uv run kairo --version
```

### The Claude Desktop extension

```bash
uv run python packaging/mcpb/build.py --default-root /path/to/kicad/projects
```

This writes `dist/kairo.mcpb`, which runs Kairo from this checkout. In
Claude Desktop open Settings, Extensions, Advanced settings, choose
Install Extension and pick it. Its settings ask for the folder your KiCad
projects are under, the tier, and optionally your Mouser and DigiKey keys.
Give `--ngspice` and `--xyce` if the simulators are not on `PATH`. With
`--wheels FOLDER` it builds a portable extension that carries Kairo's
wheels (`uv build` makes them) instead of using this checkout.

### Claude Code, or any MCP client

```bash
claude mcp add kairo -s user -- uv run --directory /path/to/Kairo kairo --allowed-root /path/to/kicad/projects --tier write
```

Any other client runs the same command. For Claude Desktop without the
extension, add it to `claude_desktop_config.json` under `mcpServers`:

```json
"kairo": {
  "command": "uv",
  "args": ["run", "--directory", "/path/to/Kairo", "kairo",
           "--allowed-root", "/path/to/kicad/projects", "--tier", "write"]
}
```

Keep projects outside KiCad's own install folder: installing or removing
KiCad replaces it.

## Use

Ask for a circuit in your own words:

> A 3.3 V rail from 5 V USB for a sensor that draws 120 mA

The server gives the model Kairo's order of work when it connects:
requirements first, then topology, values, wiring, parts, the full check,
simulation, the build and a review. Ask about a schematic you drew in the
same way: "check the power rails of my motor board".

### Tiers

| Tier | Tools offered |
|---|---|
| `read` (the default) | Look only: projects, libraries, parts, server status |
| `propose` | Also calculations, checks and simulation that write nothing |
| `write` | Also building and changing projects and boards |

### Tools

| Tool | What it does |
|---|---|
| `project` | List projects, read their parts and nets, trace a net, run KiCad's rule check, render or open a schematic |
| `library` | Search KiCad's symbols and footprints, give a symbol's pins, give the design schema |
| `parts` | Find real parts by value, look up one part number or link, fetch and read datasheets, save a part's figures |
| `calc` | Sourced formulas, the list of them, and a comparison of candidate topologies |
| `analyze` | Plan and check a design, its power tree and accuracy, check a drawn schematic, simulate |
| `design` | Build a design into a project, change it, review it, undo |
| `schematic` | Change a value or edit parts and connections in a schematic you drew |
| `board` | Place, pour, route and check a board, and write its fabrication files |
| `server` | Which build is running, and the recent calls |

### Options

| Option | What it sets |
|---|---|
| `--allowed-root DIR` | A folder the tools may read KiCad projects under; may be given more than once. Without it, the folder the server started in |
| `--tier read\|propose\|write` | Which tools are offered; `read` unless set |
| `--kicad-cli PATH` | The `kicad-cli` to use |
| `--ngspice PATH`, `--xyce PATH` | The simulators, if not on `PATH` (or `KAIRO_NGSPICE`, `KAIRO_XYCE`) |
| `--parts-catalogue FILE` | A parts catalogue; without it, the one in the cache folder |
| `--cache-dir DIR` | Where the library index, catalogue and drawings are kept: `%LOCALAPPDATA%\kairo` on Windows, `~/.cache/kairo` elsewhere |
| `--calls-per-ten-minutes N` | The most tool calls in any ten minutes, 150 unless set; 0 for no limit |

`kairo` with no arguments serves over standard input and output, which is
how an MCP client runs it; it prints nothing and waits.

### The parts catalogue

The catalogue is built on your computer from the
[jlcparts](https://github.com/yaqwsx/jlcparts) snapshot of JLCPCB's and
LCSC's parts: about 400 MB to download, 3.4 GB unpacked, and about 455 MB
kept. Once:

```bash
uv run python -m kairo.parts.catalogue fetch SNAPSHOT_FOLDER
uv run python -m kairo.parts.catalogue build SNAPSHOT_FOLDER/cache.sqlite3 CACHE_DIR/parts-catalogue.sqlite3
```

with `CACHE_DIR` the cache folder above. Run both again for a newer
snapshot. Without a catalogue, Kairo designs with the values you state.

### Stock, price and lifecycle

Kairo asks Mouser and DigiKey itself, with your own keys, one request at a
time under each service's limit, and keeps answers for a day. Set them in
the extension's settings, or in the environment Kairo runs in:

| Variable | What it is |
|---|---|
| `MOUSER_API_KEY` | A free key from [Mouser's API hub](https://www.mouser.com/api-hub/) |
| `DIGIKEY_CLIENT_ID`, `DIGIKEY_CLIENT_SECRET` | An application at [DigiKey's developer portal](https://developer.digikey.com/) |

Without keys nothing is sent; with them, only part numbers, and only to
those services.

## Licence

GNU Affero General Public License v3.0 only (AGPL-3.0-only); see
[LICENSE](LICENSE). Kairo is free to use, share and change. Anyone who
shares a changed Kairo, or runs one as a service for others, must offer
its source under the same licence, so it stays free.

The circuits are yours. The licence covers Kairo's own code, not the
schematics, boards and other files it writes for you; those carry no
terms from Kairo.

Versions published before 6 November 2026 were released under the
Apache License 2.0. Third-party licences are listed in [NOTICE](NOTICE).

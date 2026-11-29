# Getting started

## What you need

- [uv](https://docs.astral.sh/uv/getting-started/installation/), which
  installs the right Python (3.12 or newer) and every package Kairo uses.
- [KiCad](https://www.kicad.org/download/) 10, for the schematic checks
  and boards (9 reads projects too). Open it once after installing and
  keep the default global library tables when it asks: until then its
  tables are empty, KiCad's rule check cannot find any part's library,
  and Kairo writes nothing (it says so, and how to fix it).
- For simulation, [ngspice](https://ngspice.sourceforge.io/) (47 or newer)
  and, for a second opinion, [Xyce](https://xyce.sandia.gov/) (7.10).

Kairo runs on Windows (x64), macOS (Apple silicon and Intel) and Linux
(x86_64 and arm64).

## Where Kairo finds KiCad

Kairo looks for `kicad-cli` in this order and uses the first it finds:

1. the `KAIRO_KICAD_CLI` environment variable, if set (the full path to the
   executable; if that path does not exist, Kairo stops there rather than
   trying another KiCad);
2. `kicad-cli` on `PATH`;
3. on Windows, the install folder KiCad's installer recorded in the
   registry, newest version first.

A standard Windows install needs no setting, nor does a Linux one from
the distribution's packages or KiCad's PPA (`kicad-cli` is on `PATH`). A
Flatpak KiCad keeps `kicad-cli` inside its sandbox: give its path with
`--kicad-cli` or `KAIRO_KICAD_CLI`. If KiCad cannot be found,
every check that needs it reports `unavailable` and says where Kairo
looked; it never reports a pass.

## Install

No release is published yet: until one is, install [from
source](#from-source). Each release on the project's GitHub Releases
page will carry:

- `kairo.mcpb`, the Claude Desktop extension, for every platform;
- a wheel for each platform, `kairo_eda-<version>-<platform>.whl`, which
  holds Kairo with its compiled loops, for Claude Code or any MCP client.

### Claude Desktop

Install uv first. Then, in Claude Desktop, open Settings, Extensions,
Advanced settings, choose Install Extension and pick `kairo.mcpb`. Its
settings ask for the folder your KiCad projects are under and the tier:
`read` (the default) only looks, `propose` also checks and simulates,
`write` also builds and changes projects. The extension runs Kairo with
uv from the wheel it carries for your computer.

### Claude Code, or another MCP client

Install the wheel for your platform as a tool, then add the server:

```bash
uv tool install ./kairo_eda-<version>-<platform>.whl
claude mcp add kairo -s user -- kairo --allowed-root /path/to/kicad/projects --tier write
```

`-s user` makes it available in every folder; leave it out to add it for
the current folder only. `claude mcp list` shows whether it connected, and
inside a session `/mcp` shows its tools. Another client runs the same
command, `kairo` with its options; for Claude Desktop without the
extension, add it to `claude_desktop_config.json` under `mcpServers`:

```json
"kairo": {
  "command": "kairo",
  "args": ["--allowed-root", "/path/to/kicad/projects", "--tier", "write"]
}
```

Keep projects outside KiCad's own install folder: installing or removing
KiCad replaces that folder.

### From source

Working on Kairo itself needs [Rust](https://rustup.rs/) too, which builds
its compiled loops. From a clone of the repository:

```bash
uv sync
uv run kairo --help
claude mcp add kairo -s user -- uv run --directory /path/to/Kairo kairo --allowed-root /path/to/kicad/projects --tier write
```

Leave out `--tier write` for the read tier, which only looks.

To build the extension from a checkout: `uv run python
packaging/mcpb/build.py --wheels <folder of wheels>` makes a portable
bundle that carries those wheels; with no `--wheels` it builds the
local `kairo-shim` launcher against this checkout's `.venv`, with
optional `--lazy-tools` and `--idle-timeout` (default 600 s, or
`KAIRO_IDLE_TIMEOUT_S`).

## Run

```bash
kairo --help
kairo --version
```

`kairo` with no arguments starts the MCP server on standard input and
output, which is how an MCP client runs it. It then waits for a client and
prints nothing, so it is not something to run by hand.

| Option | What it sets |
|---|---|
| `--allowed-root DIR` | A folder the tools may read KiCad projects under. May be given more than once. Without it, only the folder the server was started in. |
| `--tier read\|propose\|write` | Which tools are offered (see below); `read` unless set. |
| `--kicad-cli PATH` | The kicad-cli to use, instead of the search above. |
| `--ngspice PATH`, `--xyce PATH` | The simulators to use, if they are not on `PATH`. |
| `--calls-per-ten-minutes N` | The most tool calls accepted in any ten minutes, 150 unless set. A model that passes it is told to stop and report to you. 0 turns the limit off, for a model that costs nothing to run. |
| `--parts-catalogue FILE` | A parts catalogue built by `kairo.parts.catalogue`. Without it, `parts-catalogue.sqlite3` in the cache folder if there is one. |
| `--cache-dir DIR` | Where the library index and drawings are kept. Without it, the `kairo` folder in `%LOCALAPPDATA%` on Windows, and `$XDG_CACHE_HOME/kairo` or `~/.cache/kairo` elsewhere. |
| `--lazy-tools` | Start with only `kairo_start` registered and reveal the tier's full toolset via `notifications/tools/list_changed` when a circuit task starts. |

## Starting a design

Say what you want in your own words:

> A 3.3 V rail from 5 V USB for a sensor that draws 120 mA

Nothing needs typing first. The server gives every client Kairo's
order of work in its instructions when it connects, and the model
follows it, in the order a designer works: write down what the
circuit must do and ask you for anything the request leaves out,
never choosing a value itself; choose the topology; work out the
values with the calculations; wire the circuit as a draft, with pins
from the library; choose the parts and read their figures; check the
whole design at its worst case before writing it; open it in KiCad;
and report every result that is not established. The steps
are Kairo's own and the same whichever model runs them; they name
only the tools the server's tier offers. The steps for a board come
with the board's schema, when a board is asked for.

The full steps are also a prompt named `go`, for a client that does
not pass a server's instructions on: in Claude Code type
`/mcp__kairo__go` and what you want; in Claude Desktop pick it from
the menu beside the message box.

## What the server can do so far

Tools come in three tiers, and a server offers its tier and those below
it. Start it with `--tier read` (the default), `--tier propose` or
`--tier write`.

**Read**: look at projects and libraries. Nothing is changed.

| Tool | What it gives |
|---|---|
| `project` | `list` (projects under allowed roots), `summary` (sheets, counts, power nets, portability, ERC status), `read` (parts or nets from KiCad's netlist), `trace_net` (every pin on one net), `erc` (KiCad's rule check, classified, errors first; only `clean` passes), `render` (SVG per sheet), `open` (opens the project in KiCad; KiCad 10 cannot reload automatically, so revert or reopen after later changes) |
| `library` | `find_symbol` and `find_footprint` (search installed global libraries), `symbol_pins` (a symbol's exact pin names, numbers, types and fillable form), `schema` (the exact JSON/text shape of a design, patch operations or board) |
| `parts` | `find` (real resistors, capacitors, inductors and LEDs of one value with tolerances, ratings and stock, plus regulators by output voltage), `fetch_datasheet` (downloads a maker's datasheet PDF once), `read_datasheet` (MIN/TYP/MAX limit tables with page numbers), `save` (on `propose` and `write` tiers, keeps a part's datasheet figures under its MPN) |
| `server` | `info` (version, commit, folder, whether source changed on disk since startup, whether the desktop extension matches this build, and external programs found), `recent_calls` (latest tool calls, outcomes and refusal codes, plus counts; full log is `calls.jsonl` in the cache folder) |

**Propose**: check and calculate. Nothing is written.

| Tool | What it gives |
|---|---|
| `calc` | `formula` (one calculation with a cited formula, worst case and accuracy block; `list` shows every calculation and its inputs), `compare_options` (heat, efficiency, headroom, ripple and part count per candidate topology at worst input, and which requirements fail; chooses none) |
| `analyze` | `accuracy` (every tolerance, source and `to_resolve` line), `power_tree` (rail currents, regulator loads and requirement verdicts), `plan` (pins, structure, drawing and requirement checks without writing; `draft: true` checks wiring only), `verify` (KiCad netlist and rule check of a built project), `check_schematic` (a drawn schematic read from KiCad's netlist and checked against stated facts), `simulate` (ngspice and Xyce `op`, `dc`, `tran` or `ac` checks with graphs), `simulate_schematic` (simulate named parts of a drawn schematic) |

**Write**: build and change projects.

| Tool | What it does |
|---|---|
| `design` | `apply` (builds a design into a project folder and checks it with KiCad), `edit` (changes a built project by patch operations and checks it again), `review` (built project summary, unverified items, parts with reasons, drawing and checklist), `undo` (restores the previous write) |
| `schematic` | `set_value` (changes one part's value in a drawn schematic and has KiCad confirm nothing else moved), `edit` (`add_part`, `remove_part` or `reconnect` in a drawn KiCad 10 schematic, verified by KiCad), `save_facts` (keeps stated facts about a drawn schematic in its project) |
| `board` | Places, pours and routes a built project's board, has KiCad check DRC against net classes and IPC-2221 spacing, and writes fab files when nothing blocks |

A write that fails any check leaves the project as it was. A design whose
requirement cannot be met is refused with the arithmetic. A project gets
12 write attempts per server run, and after 3 failed attempts in a row
that do not improve, further attempts are refused until the server is
restarted: the model is told to stop and report to you.

Every built project holds `kairo/accuracy-report.md`, which lists what is
and is not established and what to supply; and `kairo/backups`, the
versions each write replaced. A design that gives reasons also holds
`kairo/design-log.json` (see below).

### Why each part was chosen

A design may say why each part, net and block is as it is, under
`rationale`, keyed by a reference, a net, a block, or `design` for the
whole:

```json
"rationale": {
  "R1": {"why": "Sets the LED near 1.3 mA from the 3.3 V rail",
         "rests_on": ["calc led_current", "requirement 0: max_junction_temp"]}
}
```

Kairo keeps the reasons with the project in `kairo/design-log.json`,
written with the rest of the build, and checks none of them: no number
is read from a reason, and no result rests on one. They are there so
you can audit each choice. `design` (`edit`) changes one with
`set_rationale`, and removing a part drops its reason.

`design` (`review`) puts everything to look at in one place: each
requirement's result, the unverified ones with their `to_resolve`
lines, the circuit in plain words, each part with its value and reason,
the parts given none, the drawn sheet, and a checklist for the drawing.

The plain words come from the connections and stated values only, such
as "+3V3 (3.3V) reaches R1 (1k), then D1 (LED, A to K), then GND.", so
the circuit can be compared with what was asked without reading JSON.
Each checklist question says who answers it. Kairo answers from the
drawing's geometry and the connections where those settle it: is each
chip's decoupling capacitor drawn beside it (no part but a capacitor
nearer), do the blocks run left to right in their order, are the power
symbols upright, is any text over another. The rest (does any wire run
through a part, can each rail be followed by eye) is left for the model
to answer from the image, and its answers are reported as its own. The model reads it before it reports and fixes what
does not read right; you can open the same as a page, `review.md`,
beside the drawing in Kairo's cache folder (its path is in the
answer as `page`).

### If a model gets stuck

A model on a paid service is charged for every call, so Kairo ends a
loop itself, four ways:

- a project gets 12 write attempts per server run, and after 3 failed
  attempts in a row that do not improve, writing is refused;
- any call that has given the same answer three times running is
  refused the fourth time;
- a tool that has failed with the same error five times running is
  refused until some other call has succeeded;
- more than 150 calls in ten minutes are refused until the ten
  minutes pass.

Each refusal tells the model to stop and tell you what it was doing.
Checking a schematic again after you have edited it is not a loop: a
changed answer starts the count afresh.

### Choosing real parts

`parts` (`find`) searches a catalogue of real parts kept on your computer:

> parts find: a 10k resistor in 0603, 1% or better

It answers with a short list: part number, LCSC number, tolerance,
ratings and stock, with JLCPCB's basic and preferred parts first.

Give a part its number in a design and you need not restate its
figures:

```json
"R1": {"lib_id": "Device:R", "value": "10k",
       "params": {"mpn": "AT0603FRD0710KL"}}
```

Kairo fills in the tolerance, ratings and the like from that part's
listing, wherever the design states none, and says in the result
which figures came from the catalogue. A part number that is another
part than the one drawn (a 10k resistor with the number of a 12k one)
is reported and gives nothing.

It finds regulators too, by what they must do:

> parts find: a buck regulator for 5V out from 12V in, at least 1.5A

To source a BOM or a whole rail in one call, pass `queries` (1 to 25
lookups in a single `parts find` call, each with `kind`, `value`, `ref`
or `filters`).

A regulator's listed figures are for choosing one. They are never
filled into a design, because a listing does not say which figure
is typical and which is a limit; those come from the datasheet (see
below).

The catalogue is a distributor's listing, not the datasheet, and it
holds resistors, capacitors, inductors, LEDs and regulators, and no
other chips. To get it, once (about 160 MB to download; Kairo keeps
77 MB of it):

```bash
uv run python -m kairo.parts.catalogue fetch FOLDER
```

Then build the SQLite catalogue into Kairo's cache folder (`%LOCALAPPDATA%/kairo/parts-catalogue.sqlite3` on Windows, or `~/.cache/kairo/parts-catalogue.sqlite3` on macOS and Linux):

```bash
# Windows (PowerShell / cmd)
uv run python -m kairo.parts.catalogue build FOLDER/cache.sqlite3 %LOCALAPPDATA%/kairo/parts-catalogue.sqlite3

# macOS and Linux
uv run python -m kairo.parts.catalogue build FOLDER/cache.sqlite3 ~/.cache/kairo/parts-catalogue.sqlite3
```

Kairo finds it there by itself; `--parts-catalogue FILE` names another.
Run the two commands again for a newer snapshot.

### A chip's limits from its datasheet

The catalogue helps choose a regulator and gives none of its limits.
For a regulator or any other IC, put
its datasheet PDF under a folder Kairo may read (or in the
`datasheets` folder of Kairo's cache) and ask:

> parts read_datasheet tps54202.pdf, search "feedback voltage"

Each row comes back with what is printed under MIN, TYP and MAX in
its own column, the unit and the page. A figure under TYP is not a
limit; only MIN and MAX are. The model then writes the limit into
the design, marks it under `limits`, and cites the page as its
source. Check a row against the page: a parameter's name is read
roughly, though its figures and columns are read well.

This needs one extra package: `uv sync --extra datasheets`, or
`pip install kairo[datasheets]`.

To read a chip's datasheet only once, have its figures saved:

> parts save TPS54202, Texas Instruments, datasheet SLVSD26C revision C:
> i_limit 2.5A (page 5, a minimum), f_sw 390kHz (page 5, a minimum)

`save` also accepts `pin_roles` (mapping datasheet pin numbers or names
to `enable_high`, `enable_low`, `bootstrap`, `polarized_pos`, or
`polarized_neg`) so polarity and enable/bootstrap checks work across
vendor-specific pin names.

Any design whose part gives `"mpn": "TPS54202"` then takes those
figures where it states none, and so does a schematic you drew
whose part has that number in an MPN field. A saved figure is
marked unreviewed, and results say so, until you check it against
the page and change `"review": "unreviewed"` to `"reviewed"` in
the part's file (the tool's answer gives the file). The tool never
changes a figure you have marked reviewed.

### Part numbers in a schematic you drew

`analyze` (`check_schematic`) reads a part's number from its fields: a maker's
number from a field named `MPN`, `Part_number`, `Manufacturer Part`
or the like, or an LCSC number from a field with `LCSC` in its
name. The part then takes its saved figures, or the catalogue's,
with nothing restated. A number you give in the facts comes first.

### Tolerances you have not stated

Where a design gives no tolerance, Kairo uses a wide one of its own:
5% for a resistor, 20% for a capacitor, 30% for an inductor, 10% for
a supply from outside, 20% for a diode's forward voltage, 5% for a
regulator's output. A tolerance you state, or one from a datasheet,
always takes its place, and so does the figure listed for a part
whose number the design gives (see above).

Every result says what it rested on: `basis` is `default margins` or
`stated values`, and each default used is listed. A pass on defaults
holds for any ordinary part; a fail on defaults may pass once you
give the real figure, and the result says which to give.

Only tolerances are filled in. A fact about one part, such as a
regulator's dropout or a capacitor's ESR, is never guessed, and a
result that needs it stays `unverified`.

To change a default, or to turn them off for the last check before a
board is ordered:

```json
"policy": {"default_margins": {"resistor": "1%"}}
"policy": {"margins": "stated"}
```

### A project's own policies

A regulator's datasheet gives its thermal resistance, theta_JA, as a
typical value measured on a standard test board, not as a limit, so
Kairo cannot prove a junction temperature from it and reports the check
as `unverified`. If your project is content to reckon with the
datasheet's value plus a margin, say so in the design:

```json
"policy": {"theta_ja_margin": "20%"}
```

The check can then pass or fail, every result that used the policy says
so, and the accuracy report lists it. Kairo never chooses the margin.

### Checking a schematic you drew

`analyze` (`check_schematic`) takes a project and, optionally, facts:

```json
{"nets": {"GND": {"role": "ground"},
          "+3V3": {"role": "power", "voltage": "3.3V"}},
 "components": {"U2": {"params": {"regulator": "linear", "i_q": "5mA"},
                       "pin_roles": {"3": "enable_high"},
                       "source": "datasheet rev C, page 5"}},
 "loads": [{"net": "+3V3", "current": "120mA"}]}
```

Called with no facts it says what it read and lists the nets that have
supply pins and no stated role. Kairo does not take a net called `GND`
to be ground, or guess a rail's voltage: state them, and call it again.
Each part on a rail whose current is not known is named with what to
supply, and the rail's total is then a lower bound.

### Changing a schematic you drew

`schematic` (`set_value`) changes one value. `schematic` (`edit`) takes a list of
operations and makes them together or not at all:

```json
[{"op": "add_part", "ref": "R40", "lib_id": "Device:R", "value": "4k7",
  "footprint": "Resistor_SMD:R_0603_1608Metric",
  "pins": {"1": "+3V3", "2": "/MIDI/I2C_SDA"}, "beside": "R19"},
 {"op": "remove_part", "ref": "R19"},
 {"op": "reconnect", "pin": "R18.2", "net": "/MIDI/I2C_SCL"}]
```

A new part goes in free space near the part named in `beside`, with
a short wire and a label or power symbol on each pin; nothing you
placed is moved. A removed part takes with it only the wires and
labels that then lead nowhere. Nets are named as `project` (`read`)
names them.

A part of several units, such as a dual op amp, is added whole: each
unit goes in free space near the one before, and every pin of every
unit needs a net or a place under `no_connect`. A pin name found in
two units (an op amp's `+`) is refused; give the pin's number, or
write `+*` to mean both. On a crowded sheet the units may land far
apart.

KiCad then checks the result: the connections must be exactly those
asked for, and its rule check must have nothing it did not have
before. If not, your files are put back and the result says why.
Removing a part that leaves another part's pin joined to nothing is
refused this way; give the pin somewhere to go in the same call.

This works on schematics saved by KiCad 10. An older file is refused
with a message to open and save it in KiCad 10 first. KiCad does not
reload a schematic that changed on disk: revert or reopen the sheet
to see the change.

### Kairo's review

`analyze` (`power_tree` and `check_schematic`) also returns a review, by
rules of Kairo's own, in two kinds:

- a **fault** does not work as drawn, whoever drew it: an input alone
  on its net, a rail that feeds chips with no capacitor on it;
- a **suggestion** is where the design may well be sound and Kairo
  would do it another way, such as one decoupling capacitor shared by
  several supply pins, or an I2C line with no pull-up drawn.

Neither blocks anything. The rules read connections, not the drawing, so
a schematic laid out your own way is not marked down for it, and a part
drawn with a symbol Kairo does not recognise is given the benefit of
the doubt.

### Simulating a design

`analyze` (`simulate`) answers what a steady-state check cannot: how a rail comes up,
what plugging in a live supply does to the input, how long a filter takes
to settle. It takes a design and a request:

```json
{"analysis": {"kind": "tran", "duration": "400us"},
 "stimuli": [{"net": "VIN_5V", "kind": "step", "value": "5V", "rise": "1us",
              "resistance": "50mohm", "inductance": "1uH"}],
 "limits": [{"metric": "peak", "net": "VIN_5V", "max": "6V"}]}
```

- `kind` is `op` (every net's voltage and every part's current and
  dissipation at rest), `dc` (the same as one supply is swept from
  `v_start` to `v_stop`), `tran` (peak, overshoot, 10% to 90% rise time, settling time and peak
  source current for each net) or `ac` (gain and cutoff frequency).
- A step must state its rise time, and may state the source's resistance
  and inductance. Kairo does not choose these: they decide the overshoot.
- A limit is judged at the worst case over the tolerances the design
  states, and passes only there. A value the result depends on that has
  no tolerance leaves the limit `unverified` and is named.
- Where a number does not move one way with a value, its worst case
  lies between that value's ends. Kairo searches there: a point it
  finds that breaks the limit is a failure, and finding none leaves
  the limit `unverified`, since a search proves nothing.
- `"temperatures": ["-40degC", "85degC"]` in the analysis has each
  limit judged at those corners as well as at 27 degC. Each part must
  state how its value moves with temperature (`tempco`, such as
  `100ppm/degC`, or a ceramic capacitor's `dielectric`); one that does
  not leaves the limit `unverified` and is named.
- `"monte_carlo": {"samples": 200, "seed": 1, "distributions":
  {"R1": {"shape": "uniform"}}}` adds a sampled spread of every
  number. Only values whose distribution you state are sampled, and
  the spread is a report: it never decides a limit.
- `"loop": {"pin": "U1.ADJ", "into": "pin"}` on an `ac` analysis
  measures the feedback loop through that pin: its crossover, phase
  margin and gain margin. It is `checked` only with a maker's model
  of the part, because nothing else represents the loop.
- Each number is `checked` or `unverified` with the reason. A run in time
  through a regulator or diode model is always `unverified`, because
  those models are built from a few datasheet values and do not represent
  the part's dynamics.
- `practice` compares the response with published design practice: ringing
  on a hot-plugged ceramic input capacitor (Analog Devices AN88), inrush
  current (TI SLYT332), how ringy a response is in terms of phase margin
  (TI SLVA381B), a capacitor's rating exceeded at the peak, a rail above
  its required band on the way up.
- Graphs (`voltages.svg`, `currents.svg` or `gain.svg`), the curves as
  CSV and the netlist are saved in Kairo's cache folder, and the result
  says where. Nothing is written into the project.

`analyze` (`simulate_schematic`) does the same for part of a schematic you drew.
A whole board cannot be simulated, because most chips have no model,
so you name the parts that belong together (a regulator and its
capacitors, a filter) and state in `facts` the ground net and, as
loads, whatever the rest of the board draws from their nets. The
result says which parts and nets were in the circuit, and holds for
that circuit only.

`--models-dir DIR` names a folder of simulation models from parts'
makers. Put a model file there, write its facts as JSON (the part number
or symbol, the subcircuit, which pin each node goes to, the maker, the
source and version, the dialect and the simulators it runs on), and
record it with `python -m kairo.spice.registry DIR FACTS.json`. Kairo
then uses it for that part, names it and its hash in every result, and
refuses it if the file changes. `evals/simulation/models` has an example
for TI's LM1117-3.3 model.

ngspice must be installed, and Xyce too for a second opinion. Kairo looks
for them in `KAIRO_NGSPICE` and `KAIRO_XYCE`, then on `PATH`; or start the
server with `--ngspice PATH` and `--xyce PATH`. With one simulator the
result says no second one checked it and is `unverified`.

`--parts-dir DIR` names a folder of datasheet facts, one JSON file per
part number (see the reference for `kairo.parts`), which is where a
capacitor's DC-bias curve comes from.

The first library search in a session indexes every installed library,
which takes about half a minute; after that the index is only refreshed
for files that changed. A tool that cannot answer refuses with a stable
code such as `E_KICAD_UNAVAILABLE`, what went wrong, a `fix` saying what
to do next, and whether the same call may work if made again
(`retryable`); it never returns a partial answer that could be read as a
pass. While a call runs, a client that asks for progress hears from it
every few seconds.

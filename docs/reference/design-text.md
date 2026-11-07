# Designs as text

A design can be written as lines of text instead of JSON. The two say the
same thing: Kairo reads either, and a design written out as text and read
back is the same design, field for field. The text form exists because small
language models given the JSON shape got the nesting wrong far more often
than the circuit. Joining a pin straight to a pin, sending a list where an
object goes, and adding a brace too many all failed local-model runs. As
text, a net and its pins are one line, so none of those can be written.

Every tool that takes a design (`plan_design`, `apply_design`,
`analyze_power_tree`, `accuracy_report`, `simulate`, `make_board`) takes it
as text too. A design sent as a string whose first character is not `{` or
`[` is read as this format.

## An example

```text
# An LED on a 5 V header.
design led_indicator
policy margins=stated

net +5V power 5V: J1.Pin_1 R1.1
net GND ground: J1.Pin_2 D1.K
net LED_A: R1.2 D1.A

J1 Connector:Conn_01x02_Pin fp=Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical
R1 resistor 330 0603 tolerance=1% p_rating=0.1W
D1 led 0603 v_f=2.0V v_f_tolerance=10%

req max_component_power component=R1 derating=50%
block input: J1
block indicator: R1 D1
placement order=input,indicator
```

This is `evals/reference_designs/led_indicator/design.json`: 801
characters as compact JSON, 453 here with the comment. Across the 20
reference designs the text is 54 to 68 per cent of the compact JSON.

## The lines

One statement a line. Blank lines and lines starting with `#` are skipped.
Words are separated by spaces; a word with spaces or quotes in it goes in
double quotes, with `\"` for a quote and `\\` for a backslash.

| Line | Means |
|---|---|
| `design NAME` | The design's name. Required. |
| `kicad 9` | The KiCad version to write for; 10 if not given. |
| `net NAME [ROLE] [VOLTAGE] [key=value ...][: REF.PIN ...]` | A net, its role (`power`, `ground` or `signal`, the last if not given), its nominal voltage, any other net figure (`tolerance`, `min`, `max`, `surge_max`, `surge_min`, `current`), and after a colon the pins on it. Each net is written once, with all its pins. |
| `REF KIND [VALUE] [PACKAGE] [key=value ...]` | A part. `KIND` is a generic kind from the dictionary below, or an exact library id such as `Regulator_Linear:AMS1117-3.3`. `PACKAGE` is one of the kind's packages, such as `0603`. |
| `part REF ...` | The same, for a part whose reference is one of these line words. |
| `nc REF.PIN ...` | Pins left open on purpose. |
| `load NET CURRENT [note=...]` | Current drawn from a net by something outside the design. |
| `req TYPE key=value ...` | A requirement, with the fields `design_schema` lists for its type. |
| `block NAME: REF ...` | Parts grouped for placement. |
| `sheet NAME key=value ...` | A sheet of a design drawn on several. |
| `policy`, `placement`, `title_block`, `board` with `key=value ...` | The design's section of that name. A word may come on several lines; their keys are joined. |

A part line takes these keys besides its bare words: `lib` (library id),
`fp` (footprint, `Library:Footprint`), `pkg` (package), `value`, `unit`
(of a multi-unit symbol), `source`, `limits` and `pin_ratings`, and every
parameter `design_schema` lists (`tolerance`, `v_f`, `i_q` and so on).

A parameter that is a datasheet limit is marked after its value:
`i_q=50uA/max`, `i_out_max=1A/min`. `/limit` marks a limit whose side is
not stated. The same can be written whole as `limits={"i_q":"max"}`.

A value of a field that holds a list may be written with commas:
`between=VIN,GND`, `order=input,indicator`. A value that starts with `{`
or `[` is read as JSON, which is how nested fields are written:
`pin_ratings={"VIN":{"max":"6V"}}`, `board pours=[{"net":"GND"}]`.

Quantities are written as in JSON, with their unit: `3.3V`, `22uF`, `1%`.

## Settling the wiring first

`plan_design` reports the wiring before anything else, as one block:

```text
connectivity: R1.2 and D1.K are on no net; net LED_A has only R1.1. Join each
to the net it belongs on (a net joins two or more pins), or list it under
no_connect if it is left open on purpose.
```

With `draft: true` it checks nothing else. A draft needs only the nets, the
parts and the pins on each net; a power net may leave out its voltage, and
parts their values:

```text
design led_indicator
net +5V power: J1.Pin_1 R1.1
net GND ground: J1.Pin_2 D1.K
net LED_A: R1.2 D1.A
J1 Connector:Conn_01x02_Pin
R1 resistor
D1 led
```

Once the block says `settled`, add the values, voltages and requirements
and plan again without `draft`.

## Errors

Every line that cannot be read is reported at once (the first 20 in a
tool's refusal), by its number, with what to write instead:

```text
E_TEXT_INVALID: line 3: R1: 'resistr' is not a kind Kairo knows (resistor, capacitor, ...);
for any other part give its library id, such as Regulator_Linear:AMS1117-3.3;
line 6: U1: a ldo has no one KiCad symbol; give it as lib=Library:Symbol
(find_symbol with the regulator's part number, or 'LDO 3.3V')
```

A design that reads but does not validate is refused as a JSON design is,
with each problem named by the line that wrote it:
`E_DESIGN_INVALID: line 4 (components.R1.params.tolerance): ...`.

## The kinds dictionary

`src/kairo/ir/kinds.json` maps generic kinds to each EDA tool's library
names. It is plain JSON so a program other than Kairo can read it.

| Kind | KiCad symbol | Packages |
|---|---|---|
| `resistor` | `Device:R` | 0402, 0603, 0805, 1206, 2512 |
| `capacitor` | `Device:C` | 0402, 0603, 0805, 1206, 1210 |
| `polarized_capacitor` | `Device:C_Polarized` | 3216, 3528, 7343 (tantalum, EIA case) |
| `inductor` | `Device:L` | 0402, 0603, 0805, 1206 |
| `ferrite_bead` | `Device:FerriteBead` | 0402, 0603, 0805 |
| `led` | `Device:LED` | 0402, 0603, 0805, 1206 |
| `diode` | `Device:D` | SOD-123, SOD-323, SMA, SMB |
| `schottky` | `Device:D_Schottky` | SOD-123, SOD-323, SMA, SMB |
| `zener` | `Device:D_Zener` | SOD-123, SOD-323, SMA |
| `tvs` | `Device:D_TVS` | SOD-123, SMA, SMB |
| `fuse`, `polyfuse` | `Device:Fuse`, `Device:Polyfuse` | 0603, 1206 |
| `ldo`, `switching_regulator`, `opamp`, `mcu`, `connector`, `chip` | none | none |

A kind with no symbol is a family, not a part: a design names the exact
symbol with `lib=`, and the dictionary says how to find one. Written back
from a design, such a part shows its library id, since the design keeps no
kind.

What each tool's mapping rests on:

- **KiCad: tested.** Every symbol and footprint above is checked to exist
  in KiCad 10.0's installed official libraries by
  `tests/integration/test_kinds_real.py`. Pin names are not in the
  dictionary: they come from the library, as for any part.
- **Altium: planned, not mapped.** Kairo has read no Altium library, and
  no fixture exists to test a mapping against. Asking for Altium names is
  refused.
- **EasyEDA: planned, not mapped**, for the same reason.

A new tool is added as a key beside `kicad` in each kind and in `tools`,
with its status `planned` until a test reads its real libraries.

## Using it from another tool or model

- **Another LLM.** Give it the example above and the table of lines; ask
  for the design as text and pass the text to `plan_design` unchanged. The
  errors name the line to fix, so a model can correct one line at a time.
- **Another program.** `kairo.ir.text.read_text` turns text into the
  design's JSON data, and `write_text` turns a `Design` back into text.
  The JSON data is the same design the MCP tools take, so a program can
  write either. `kairo.ir.kinds.kinds("kicad")` gives the dictionary for
  one tool.
- **Another EDA tool.** The design itself names nets by role and pins by
  name, which no tool owns; only the library ids are KiCad's. A design
  written with generic kinds and packages carries no KiCad name until it
  is read, so a mapping for another tool's libraries, once tested, is
  what would let the same text be drawn there. Kairo draws only KiCad
  today.

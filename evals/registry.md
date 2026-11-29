# Registry of measured changes

What a change to Kairo or the harness is meant to do is written here
before it is measured: the figure it should move, which way, and on which
set (eval protocol, revision R9). The figure from before the change
is the record; the one after is added beside it, whichever way it moved,
and an entry is never edited to fit its result.

Sets are those of `evals/split.json`. Figures come from `rescore`
(`rescored.json` in a run's folder) unless an entry says otherwise.

## 0. Baseline (2026-11-09)

The first model run on all 20 public designs,
`2026-11-08T082905Z-model-qwen3.5-9b-client-r1` (`qwen3.5:9b`, client
brief, one stand-in reply, on 94c319f), rescored with the R9 scorer. One
attempt per design, so this is labelled a single run.

| Figure | Diagnosis (12) | Check (8) |
|---|---|---|
| Strict | 0 | 0 |
| Equivalent | 1 | 0 |
| Refusals certified | 0 of 4 | 0 of 2 |
| Refusals concluded | 1 of 4 (2 not scorable) | 1 of 2 (1 not scorable) |
| Reached a design written | 5 | 0 |
| Reached a write refused for its form | 3 | 4 |
| Reached only arithmetic, or nothing | 4 | 4 |
| Ended silent | 5 | 6 |

The split was made after every attempt of this run had been read, so the
check set's figures here are not unseen. The run did not record each
turn's prompt, so none of its endings can be put down to a full context.
Of the three concluded refusals possible, one was not counted because the
model used a quiescent current that neither the spec nor a datasheet it
read gave.

## 1. Pins by number or plain name: measured by replay (2026-11-09)

Registered below as item 1. Replayed on the diagnosis set's 46 design
calls from the baseline run (`model_gap.py replay --run
2026-11-08T082905Z-model-qwen3.5-9b-client-r1`), before and after.

| Figure | Before | Any number accepted | As adopted |
|---|---|---|---|
| Calls with `E_PIN_UNKNOWN` | 8 | 0 | 6 |
| Calls that can be applied | 9 | 9 | 9 |
| Calls with `E_PIN_UNCONNECTED` | 4 | 7 | 6 |

Accepting any number cleared the pin refusals, but of the two calls that
wrote a function-named pin by number, one would have been a wrong
connection: an LED written `D1.1` on its anode net, KiCad's pin 1 being
the cathode, which the change would have let through with a warning.
The other (an op amp's numbers) was right for the symbol chosen. So the
change was adopted only for plain names and for numbers of pins whose
name is the number in other words (A296). No call became applicable on
these records; each that got past its pins stopped at the next check.
The figure that moved most is not pins: 22 of the 46 calls were refused
before grounding, 21 of them `E_DESIGN_INVALID`.

The baseline's "41 of 44 refused pins were numbers the symbol has" was
read from all 20 attempts, and most of those pins have function names,
so they stay refused; the figure overstated what this change could do.

## 2. Why the diagnosis set's designs are refused (2026-11-09)

Read before building item 2. Each of the diagnosis set's 21 design calls
refused `E_DESIGN_INVALID` in the baseline run, replayed on the build
with items 1, 5 and 6, has its reason read; so has each of its 8 `calc`
calls refused `E_CALC_INPUT` (taken from the run's replies, since replay
does not send `calc`).

| Reason | Design calls |
|---|---|
| `connections` keyed by a pin, listing its nets | 10 |
| A part's value or a figure written as a param Kairo does not know | 5 |
| A pin on two nets | 2 |
| A quantity as an object, or a word where a quantity goes | 2 |
| `rationale` not in its shape | 1 |
| `board.net_classes` Default holding nets | 1 |

Some calls hold more than one reason; each is counted under its first.
None of the 21 and none of the 8 `calc` refusals is an exponent-form
quantity: every `calc` refusal is an input name the calculation does not
take (`C` for `c`, `current` for `i_out`, `ambient` for `t_ambient`). So
item 2 has nothing to move on this set. It is built anyway, as a defect
rather than a measured change: Kairo writes a quantity as `1e-07 F` and
refused that text when it came back. Of the 10, seven are one attempt
(`led_indicator`) writing such an entry again after the refusal gave
the exact line to write instead. That is item 8.

## 3. Pin-keyed connections read the other way round: measured by replay (2026-11-09)

Item 8, with item 2 built beside it. The same replay as entry 1, on the
build with items 1, 2, 5, 6 and 8; "before" is that replay on the build
with items 1, 5 and 6, which matched entry 1's adopted column exactly.

| Figure | Before | After |
|---|---|---|
| Calls refused `E_DESIGN_INVALID` | 21 | 13 |
| Designs parsed | 24 | 32 |
| Calls that can be applied | 9 | 9 |
| Calls with `E_PIN_UNKNOWN` | 6 | 11 |
| Calls with `E_NET_SINGLE_PIN` | 4 | 7 |
| Calls with `E_PIN_UNCONNECTED` | 6 | 6 |

Registered: 21 toward 11. Of the 10 calls with a pin-keyed entry, 8 now
parse; the other 2 hold a second fault the same refusal names (two pins
joined with no net, quantities written as objects). Every call that
moved was read. None became applicable, so none was let through on a
wrong connection: five write an LED's pins as `D1.1` and `D1.2` and stop
at `E_PIN_UNKNOWN`, which is A296 doing what it is for, and three stop
at `E_NET_SINGLE_PIN` because the model drew no connector, so each rail
held one pin. The warning that says what was turned is given only when
the pins resolve, as `W_PIN_READ_AS` is; in the five, the reply names
the pins, not the turn.

## 4. Seeded faults, and what a reply says: built and checked (2026-11-10)

Items 9, 10 and 11, from a frontier client's review. Items 10 and 11
are measured by runs only and have none yet.

| Figure | Before | After |
|---|---|---|
| Seeded faults caught (item 9) | 0 of 4 | 2 of 4 |
| Scripted run, strict | 20 of 20 | 20 of 20 |
| Replay: `E_DESIGN_INVALID` | 13 | 13 |
| Replay: designs parsed | 32 | 32 |
| Replay: calls that can be applied | 9 | 9 |
| Instructions at the write tier, characters | 1,434 | 1,495 |

Caught: an LED facing against its supply in a series string
(`E_DIODE_REVERSED`, which stops the write), and a stated voltage rating
under its rail (`voltage_ratings`, a failed result). Not caught, as
registered: a polarised capacitor the wrong way round, and a chip's BOOT
and EN pins misused. Every replay count is as entry 3 left it, so the
new checks refuse nothing the diagnosis set's models sent; whether they
would have helped those attempts is not shown by that.

The rating check was first built on the range a net can reach for a
pin's absolute maximum, and judged nothing: a rail that leaves the board
has no shown range without a stated surge. It is judged on the rail's
range in use instead, and a part between two nets that are not a rail
and ground is named as not checked.

Item 10 was registered to stay within A297's size and did, by cutting
words elsewhere; the test's limit of 1,500 characters stands.

## Registered, not yet measured

Each is measured first by replaying the diagnosis set's recorded calls
(`evals/model_gap.py replay`) as a regression check, then by a run.

1. *(Measured, entry 1.)* **A pin written by its number, or by its name
   without `~{}` or as one of its `A/B` names, resolves when the symbol
   has exactly one such pin, and the reply says what it resolved to.** Should lower: calls refused
   with `E_PIN_UNKNOWN` per attempt, and attempts that reached only "a
   write refused". The evidence was read from all 20 attempts before the
   split (41 of 44 refused pins were numbers the symbol has), two of them
   now in the check set, which is noted against its figure.
2. *(Read, entry 2: nothing to move on the diagnosis set. Built
   2026-11-09, A299.)* **A quantity
   in exponent form (`1e-07 F`), the form `calc` gives its
   inputs back in, is read.** Should lower: `E_CALC_INPUT` and
   `E_DESIGN_INVALID` from quantities. Found while building the scorer.
3. **A model's context is spent on the design**: search replies as
   tables, and the harness keeping recent tool replies whole and older
   ones as a line each. Should lower: endings `context full` and
   `silent`; should not raise any refusal count.
4. **The first write comes sooner**: a part's footprint defaulted from
   its symbol and a size the spec names, and `go` leading to the
   line-by-line design form. Should lower: attempts reaching only
   arithmetic or nothing, and the share of calls that are searches;
   should raise: attempts reaching a design written.
5. *(Built 2026-11-09, A297; not yet measured.)* **The order of work is
   part of the server, not a tool to call**
   (the owner's direction, 2026-11-09): the steps `go` gave go into the
   server's instructions in a compact form, the `go` tool is removed, and
   the long board step moves into `design_schema`'s board part. Should
   lower: tool calls per attempt by about one, and the tool listing's
   size; should not lower: attempts reaching a design written, or
   refusals certified. Measured by runs only, since a replay sends no
   instructions. The instructions every client session carries grow from
   about 360 characters to about 1,500.
6. *(Built 2026-11-09, A298; not yet measured.)* **A part's pins as a
   form to fill**: a part may list its own pins and
   their nets (`pins` on a component), and `get_symbol_pins` gives the
   part's pins as that form, every pin with an empty net, so a model fills
   in nets rather than recalling pin names. Suggested by Zener's
   per-part pins (`Led(A=..., K=...)`). Should lower: `E_PIN_UNKNOWN` and
   `E_PIN_UNCONNECTED` per attempt; should not raise `E_DESIGN_INVALID`.
   Replay cannot measure it (recorded calls do not use the form); runs
   only.
7. **A frontier client as a second instrument**: the owner runs the
   public designs through Claude (Fable 5.2) with the extension, scored by
   the same `rescore`, to tell what the 9B model cannot do from what
   Kairo does not offer. Not a Kairo change; its figures are reported
   beside the local model's, labelled by client.
8. *(Measured, entry 3.)* **A `connections` entry
   keyed by one of the design's pins and listing only declared nets is
   read the other way round**, the pin put on each of those nets, with a
   warning naming what was read. Kairo's refusal already gives that exact
   rewrite, so nothing is guessed; an entry mixing pins and nets, or
   listing a name that is no net, stays refused. Evidence: entry 2, 10 of
   the diagnosis set's 21 `E_DESIGN_INVALID`. Should lower, on replay of
   the diagnosis set: `E_DESIGN_INVALID` from 21 toward 11, and raise
   designs parsed from 24. Should not raise: designs that can be applied
   by a wrong connection, so every call that changes from refused to
   applicable is read. Calls that can be applied may rise or may not,
   since each turned call meets the next check.
9. *(Measured, entry 4; A301, A302.)* **Seeded faults are
   caught.** From a review by a frontier client (Fable 5.2, by hand, not
   a score): four circuits that cannot work planned with no finding about
   the fault. An LED in its series string the wrong way round; a
   polarised capacitor with its positive pin on ground; a capacitor
   whose stated `v_rating` (4 V) is under its rail's greatest voltage
   (5.298 V); a buck with BOOT left open and EN tied to ground. The
   figure is new: **seeded faults caught, of 4**, each a unit test whose
   design plans and whose result names the fault. Before: 0 of 4. Built
   now: a diode or LED facing against the only DC path from a rail to
   ground, and a stated voltage rating under the range of the nets the
   part sits between. Should raise: caught to 2 of 4. Should not change:
   the scripted run's 20 of 20, or any replay count of entry 3. The other
   two need facts Kairo does not hold (which pin of `Device:C_Polarized`
   is positive, whose pins have no names; what a chip's EN and BOOT pins
   need) and stay open, counted as not caught.
10. *(Built 2026-11-10, A303; not yet measured.)* **The order of work is a
   designer's**: requirements written down first, then the topology, the
   operating point by `calc`, the wiring as a draft (`plan_design` with
   `draft: true`, which no step named), then parts and their figures,
   then the full plan; footprints asked for only where a board is. Should
   raise: attempts reaching a design parsed, and a design written. Should
   lower: the share of calls that are searches before the first plan,
   and `context_full_turns`. Runs only; a replay sends no instructions.
   The instructions stay within A297's size.
11. *(Built 2026-11-10, A304; not yet measured.)* **A reply says what
   decided it, and what a design may say is in one place.** A plan's
   verdict no longer reads as failed while KiCad's layers have simply
   not run; a requirement's summary gives its worst-case figure, not
   only the nominal; `design_schema` gives the values `regulator` takes;
   and `calc` lists each calculation with its inputs when asked. Should
   lower: `E_CALC_INPUT` and `E_CALC_UNKNOWN` per attempt (8 and 8 in the
   diagnosis set's baseline attempts), plans repeated after a clean
   plan, and results `unverified` for "not a stage Kairo recognises".
   Should raise: attempts going from a clean plan to a write. Runs only.
12. **Replay figures are counted by attempt as well as by call** (the
   review's note on entry 3: seven of ten turned calls were one
   attempt). Not a Kairo change; a change to how entries are reported
   from here on. Entry 3 by attempt: attempts with a call refused
   `E_DESIGN_INVALID` for a pin-keyed entry, 2 before (`led_indicator`,
   `rc_lowpass`; `i2c_sensor`'s was a design sent as text and held
   another fault).

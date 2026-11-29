# How Kairo is developed

How to decide what to build, how to build it, and how to know it worked.
[Writing code and docs](development.md) covers how a change is written;
this covers the judgement before and after. It is for anyone working on
Kairo, a person or a model, and it holds what the project learned the
hard way.

## What Kairo is for

A model with Kairo's tools should produce a circuit a good engineer would
sign. Everything else serves that. Two failures matter more than any
other, and they pull in opposite directions:

- **A wrong circuit that passes.** The worst outcome: the user trusts it.
- **A right circuit that is refused, or never reached.** The common
  outcome with a small model: it stops, loops, or runs out of context.

Every change moves one of these. Know which, and check that it did not
move the other the wrong way.

## Think as the designer would

Kairo's order of work, its checks and its refusals should be those of an
engineer at the bench, in this order:

1. What must hold, written as limits that can be tested.
2. The topology, chosen by what each candidate fails.
3. The operating point, by calculation.
4. The wiring, by following the current: supply in, through each part,
   to ground; then every remaining pin of every chip.
5. The parts, and each one's figures from its datasheet.
6. Every limit at its worst case.
7. What nobody asked: each rating against its stress, each polarised
   part's direction, whether it starts.
8. Simulate what turns on time or frequency. Build. Look at it.

When a tool, a schema field or a message fights this order, the tool is
wrong. Step 7 is where Kairo is thinnest: a requirement checked well says
nothing about the faults no requirement names. When you add a check, ask
what an experienced reviewer would catch at a glance that Kairo still
passes.

## Decide by evidence, in this order

1. **Read what happened.** Read the diagnosis set's attempts and the
   replies Kairo gave. Count causes before choosing one. The cause you
   expected is often not the largest: exponent-form quantities were
   registered as a fix and turned out to be none of 21 refusals, while
   one shape of `connections` was ten of them.
2. **Register before you build.** Write in `evals/registry.md` what the
   change is, the figure it should move, which way, and on which set.
   A change with no figure is a preference, and may still be right, but
   say so.
3. **Build the smallest thing that moves the figure.**
4. **Measure, and record whichever way it went.** A prediction that
   missed stays in the registry as it was written.
5. **Read every case that changed.** A count that improved says nothing
   about why. When refusals fall, read each call that now passes and ask
   whether it should.

A number that moves in our favour is a reason to look harder. Seven of
ten "fixed" calls in one measurement were a single attempt looping, so
count by attempt as well as by call.

## Loosening and tightening

A change either accepts more or refuses more. Treat them differently.

- **Accepting more** (a pin by number, a connection written the other
  way round) is safe only when nothing is guessed: the input has exactly
  one reading, built from names the design already holds. Say what was
  read, as a warning. Then run the seeded faults: a loosening must not
  let a wrong circuit through. Accepting any pin number was measured,
  found to connect an LED backwards, and narrowed before it shipped.
- **Refusing more** (a new guardrail) is safe only when the fault is
  certain from what the design states. Judge the one shape you can
  prove and leave the rest alone: a reversed LED is refused only in a
  series string with a single current path, and a plain diode is not
  judged, since one facing against its rail is often meant. Then run the
  scripted designs: a guardrail must not refuse a sound circuit.

When a check cannot judge something, it says so by name. It does not
pass it and does not fail it. A summary that covers what it did not
check is worse than no result.

## Never fill in a fact

A number Kairo reports is computed by tested code from stated inputs, or
it is not reported. A missing datasheet figure is `unverified`, with the
part and the input named. This is the property that makes the rest worth
having, and it is the first thing a convenient shortcut breaks.

The two exceptions are both Kairo's own figures, never a part's: a
missing tolerance takes a wide default, and a rating has a share above
which a result says the part runs close. Each is named in every result
that used it, each is overridden by a stated figure, and neither turns a
fail into a pass.

## Write for the model that reads it

Every reply is read by a model with little context and no patience.

- **A refusal names the fix.** The exact line to write, not the rule
  that was broken. If the same refusal is met twice in one attempt, the
  message failed, or the input should simply be read.
- **Vocabulary is given once, in one place.** A name a model can learn
  only from an error (a calculation's inputs, a parameter's allowed
  words) will be guessed wrong first.
- **Say what decided a result.** The worst-case figure and its corner,
  not only the nominal.
- **Nothing reads as failure unless it is one.** A check that has not
  run yet is pending, not `false`.
- **Count the characters.** The instructions and the tool listing are
  paid for by every session; the schema by every design. Each has a
  limit held by a test. Add a line by removing one.

## Keep the instruments honest

- The holdout is never read. Its misses are counted.
- The check set is counted, not read. Only the diagnosis set is read.
- A score taken after tuning sits beside the one before; the earlier one
  is the record.
- What a person or a frontier model tries by hand is a review, not a
  score. It is a good source of things to register.
- A local model at zero passes can only show intermediate outcomes
  moving. Say that when reporting them.

## Small habits that save days

- Run the full suite before calling anything done, and read its result
  rather than assuming it. A failure that passes alone is a load flake
  until shown otherwise, and that is a claim to check, not a reason to
  ignore it.
- A regression test must go red with its fix reverted.
- Check a reply's arithmetic by hand once when a check is new.
- Prefer deleting to adding. A branch the new code made unreachable goes
  in the same change.
- When a first attempt at a check judges nothing, find out why before
  loosening it. The voltage-rating check first used the range a net can
  reach in a surge and judged no part at all; the rail's range in use
  was the right stress.
- Leave what is open written down in the handoff log, with the reason it was
  left, so the next session does not rediscover it.

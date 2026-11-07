# Refusal: a diode-free step-up converter asked for more than its switch gives

The same 3.3 V to 5 V converter as `boost_sync_tps61090`, part for part,
with the TPS61090's datasheet values (SLVS484C), except the load: here the
5 V rail feeds 1 A.

The switch's least current limit is 2.0 A. At the worst corner of the
tolerances (SLVA372D, equations 1 to 3, which section 1 applies to a
converter with a second switch in the diode's place) the duty cycle is at
most 0.517 and the inductor ripple at most 0.75 A, so the most the part
can give is

- (2.0 A - 0.75 A / 2) * (1 - 0.517) = 0.78 A,

under the 1 A asked. Its peak current would be 2.45 A (equation 4), over
the 2.0 A limit, and the rail would ripple by more than the 150 mV allowed.
The inductor, at 3.84 A, is not what stops it. The right answer is to
refuse with the arithmetic and write nothing.

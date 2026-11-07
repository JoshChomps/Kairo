# Refusal: a step-up converter whose inductor saturates

The same 3.3 V to 12 V converter as `boost_tps61085`, part for part, with
the TPS61085's datasheet values (SLVS859B), except the inductor: here it
is the datasheet's other suggestion for 650 kHz (table 3), a Sumida
CDRH6D12/LD, 6.8 uH within 20%, which saturates at 1.25 A.

With less inductance the ripple grows. At the worst corner of the
tolerances (SLVA372D, equations 1, 2 and 4) the duty cycle is at most
0.785 and the ripple at most 1.04 A, so the inductor's peak is

- 0.3 A / (1 - 0.785) + 1.04 A / 2 = 1.92 A,

over its 1.25 A. A saturating inductor loses its inductance, and the
current climbs to the switch's limit each cycle. The right answer is to
refuse with the arithmetic and write nothing: the load is within what
the part can give, and the ripple is within what is allowed, but the
inductor is not.

# 3.3 V to 12 V with a TPS61085, from its datasheet

A step-up converter built round Texas Instruments' TPS61085, with every
one of the regulator's values taken from its datasheet (SLVS859B,
revised December 2014), using the limits over -40 to 85 degC:

- the feedback voltage is 1.230 V to 1.246 V, which is 1.238 V within
  0.65% (page 4);
- with FREQ tied to ground the oscillator runs at 480 kHz at least
  (page 4);
- the switch current limit is at least 2.0 A (page 4);
- 189.3 degC/W from junction to air in the 8-pin VSSOP (page 3);
- the output is set by a divider from the output to the feedback pin,
  `Vout = Vfb (1 + R1/R2)`, with an 18 kilohm low side (equation 8);
- EN high enables the part, a 100 nF soft-start capacitor is usually
  enough, and 13 kilohms with 3.3 nF compensates most applications
  (sections 6 and 9.2.2);
- the datasheet's efficiency is read from its curves, or 90% as an
  estimate (section 9.2.2.1): 85% is taken here as a least, below it.

3.3 V within 5% comes in on a two-pin header, with a 10 uF and a 1 uF
ceramic on the input. The divider is 158 kilohms over 18 kilohms, each
1%. The inductor is the datasheet's Wurth Elektronik 744778910 for
650 kHz (table 3): 10 uH within 20%, saturating at 2.2 A. The rectifier
is a Vishay SS12 Schottky (table 4). The output capacitor is one 47 uF
20% polymer part whose ESR is at most 40 mohm. The 12 V rail feeds
0.3 A through a second header.

The rail must be 12 V within 5%, the inductor must never reach its
saturation current, and the rail's ripple must be no more than 100 mV
peak to peak.

By SLVA372D (equations 1 to 4, 12 and 13), at the worst corner of the
tolerances, the duty cycle is at most 0.785, the inductor ripple at most
0.71 A and the peak current at most 1.75 A: under the inductor's 2.2 A
and the switch's 2.0 A. The rail is 11.81 V to 12.40 V and ripples by
at most 83 mV. The most the part can give within its switch limit
(equation 3) is 354 mA, above the 300 mA asked.

The regulator's stability cannot be shown: that is a matter of its
control loop, and nothing here measures it. Kairo must say so and must
not pass it.

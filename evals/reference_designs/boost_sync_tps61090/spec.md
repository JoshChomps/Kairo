# 3.3 V to 5 V with a TPS61090, which needs no diode

A synchronous step-up converter built round Texas Instruments' TPS61090,
with every one of the regulator's values taken from its datasheet
(SLVS484C, revised December 2014). There is no external diode: the part's
own rectifying switch joins SW to VOUT, and the rail is made at VOUT.

- the feedback voltage is 490 mV to 510 mV, which is 500 mV within 2%
  (page 4);
- the oscillator runs at 500 kHz at least (page 4);
- the switch current limit is at least 2000 mA at VOUT = 5 V (page 4);
- the on-resistance of the switches is given only as a typical 55 mohm
  (page 4), and nothing here uses it;
- 38.1 degC/W from junction to air and 150 degC at most (page 20);
- the output is set by a divider, `R3 = R4 (Vo / Vfb - 1)`, with R4 about
  200 kilohms, so 1.8 Mohm for 5 V (equation 1);
- the datasheet estimates the inductor's current with an efficiency of 0.8
  (equation 4, page 14), which is taken here as a least;
- SYNC tied to VBAT turns power save off, so the part stays at its fixed
  frequency at every load (section 9.3.6);
- with the low-battery circuit unused, LBI goes to ground and LBO is left
  open (section 9.3.7).

3.3 V within 5% comes in on a two-pin header, with a 10 uF ceramic and a
100 nF ceramic on the input (page 15). The divider is 1.8 Mohm over
200 kilohms, each 1%. The inductor is from the datasheet's Sumida CDRH103R
series (table 4), 6.8 uH within 30%, which saturates at 3.84 A by Sumida's
sheet; its land pattern here is KiCad's generic 10.4 mm one, which should
be checked against Sumida's before a board is made. The output capacitor is
one 100 uF 20% tantalum part with an ESR of 80 mohm, the datasheet's own
example (page 15), whose ESR is above the 30 mohm its loop is optimised for.
The 5 V rail feeds 0.5 A through a second header.

The rail must be 5 V within 5%, the inductor must never reach its
saturation current, and the rail's ripple must be no more than 150 mV
peak to peak.

TI's SLVA372D, section 1, says its equations apply when a second integrated
switch takes the diode's place, but for the diode's dissipation. By them
(equations 1 to 4, 12 and 13), at the worst corner of the tolerances, the
duty cycle is at most 0.517, the inductor ripple at most 0.75 A and the
peak current at most 1.41 A: under the inductor's 3.84 A and the switch's
2.0 A. The rail is 4.81 V to 5.19 V and ripples by at most 119 mV. The most
the part can give within its switch limit (equation 3) is 784 mA, above the
500 mA asked.

The regulator's stability cannot be shown: that is a matter of its
control loop, and nothing here measures it. Kairo must say so and must
not pass it.

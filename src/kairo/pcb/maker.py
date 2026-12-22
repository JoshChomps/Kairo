"""The board maker's limits that layout keeps to wherever it lays copper.

The figures are JLCPCB's, as the router has always taken them; a design
for another maker states its own in the board's classes and rules, which
the router reads first.
"""

#: The least distance between two drill holes, edge to edge, whatever their
#: nets, in mm (JLCPCB: 0.2 mm via to via). A through pad's hole is taken as
#: its copper, which holds it.
HOLE_GAP = 0.2
#: The narrowest track the maker builds on 2 oz outer copper, in mm (JLCPCB:
#: 0.15 mm); a track necks no further leaving a fine-pitch pad.
MIN_TRACK = 0.15

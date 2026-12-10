# KLayout through the bridge

`klayout(action='run', command=<Python>)` runs Python inside the live KLayout: editor mode, with the `sg13g2`
technology and the PDK's PCell libraries. `pya` is imported, and the namespace persists across requests. The reply
holds what the code printed, then `RESULT: <repr of its last expression>`, or `RESULT: ERROR (...)` with the
traceback. KLayout's Python API: https://www.klayout.de/doc/code/index.html

Actions: `start` (opens `file_path` if given), `open` (`file_path`, in a new view), `status` (the views: file,
cell, technology, unsaved), `screenshot` (PNG of the current view with every hierarchy level drawn, as an image),
`stop` (closes KLayout: unsaved changes are lost), `run_terminal_command`.

## A layout from PCells

Tested:

```python
mw = pya.MainWindow.instance()
cv = mw.create_layout("sg13g2", 1)        # technology sg13g2; mode 1: in a new view
view = mw.current_view()
ly = cv.layout()                          # database unit 0.001 um
top = ly.create_cell("inv")
cv.cell = top
def device(name, x_um, y_um, **params):
    pcell = ly.create_cell(name, "SG13_dev", params)    # the PCell variant with these parameters
    top.insert(pya.DCellInstArray(pcell.cell_index(), pya.DTrans(pya.DVector(x_um, y_um))))
    return pcell
n = device("nmos", 0, 0, w="1u", l="0.13u", ng=1)
p = device("pmos", 0, 3, w="2u", l="0.13u", ng=1)
ly.write("/foss/designs/inv/inv.gds")
view.zoom_fit()
(str(n.dbbox()), str(p.dbbox()))
```

- Place with `pya.DTrans(pya.DVector(x, y))`, in micrometres. `pya.DTrans(0, 3)` with integers is the
  (rotation, mirror) constructor: it mirrors the cell instead of moving it.
- PCell parameters are strings with units (`w="1u"`), as the PCell declares them. List them:
  `[(p.name, p.default) for p in pya.Library.library_by_name("SG13_dev", "sg13g2").layout().pcell_declaration("nmos").get_parameters() if not p.hidden]`.
  The guide `devices` lists the PCells.
- `cell.dbbox()` is a cell's extent in micrometres. A MOS PCell's terminals are its pin shapes: source and drain
  on Metal1.pin (8/2), the gate on GatPoly.pin (5/2). Read them to route to them:
  `[s.dbbox() for s in pcell.shapes(ly.layer(8, 2)).each()]`.

## Shapes, layers, labels

`ly.layer(<layer>, <datatype>)` returns a layer's index; `top.shapes(<index>).insert(pya.DBox(x1, y1, x2, y2))`
draws a rectangle in micrometres; `pya.DPath` and `pya.DPolygon` draw the others.

| Layer | drawing | pin | text |
|---|---|---|---|
| Activ | 1/0 | 1/2 | |
| GatPoly | 5/0 | 5/2 | |
| Cont | 6/0 | | |
| nSD | 7/0 | | |
| Metal1 | 8/0 | 8/2 | 8/25 |
| Metal2 | 10/0 | 10/2 | 10/25 |
| pSD | 14/0 | | |
| Via1 | 19/0 | | |
| Via2 | 29/0 | | |
| Metal3 | 30/0 | 30/2 | 30/25 |
| NWell | 31/0 | 31/2 | 31/25 |
| Substrate | 40/0 | | 40/25 |
| TopMetal1 | 126/0 | 126/2 | 126/25 |

All of them: `$PDK_ROOT/$PDK/libs.tech/klayout/tech/sg13g2.lyp`. Vias between metals: the `via_stack` PCell
(`b_layer="Metal1"`, `t_layer="Metal2"`, `vn_columns`, `vn_rows`).

A net's name for LVS is a text label on the metal's text layer, over a shape of that metal, as in IHP's standard
cells: `top.shapes(ly.layer(8, 25)).insert(pya.DText("VDD", pya.DTrans(pya.DVector(x, y))))`. Label every port
of the cell with its schematic name.

## Symmetric layout

Symmetry comes first (execution contract, rule 10). Tested on a 5-transistor OTA (pair, mirror, tail):

- Draw the transistors of a matched pair as single fingers (`ng=1`) and abut the fingers of a row so that
  neighbours share a source/drain strip. In a MOS cell the strips are Metal1 at x 0.07 to 0.23 µm and one strip
  pitch further (1.38 µm at `l="1u"`; read yours: `[s.dbbox() for s in pcell.shapes(ly.layer(8, 0)).each()]`),
  so a finger whose left strip is centred at `x` goes at `x - 0.15`. Order the fingers A B B A (common centroid):
  LVS combines the parallel fingers into the schematic's device, their widths adding up.
- Below `w="0.3u"` the MOS PCell draws a dogbone: the diffusion is 0.3 µm tall at the contacts with the channel
  centred in it, the strip pitch is `l` + 0.44 µm (`l` + 0.38 µm from 0.3 µm up), the gate starts 0.22 µm right of
  the left strip's centre (0.19 µm), and the gate's end caps reach 0.18 µm beyond the centred channel, not beyond
  0 and `w`. Gate extensions and bars placed by the wide geometry miss the gate by 0.03 µm (Gat.b, Gat.d). Tested,
  nmos and pmos, at `w` 0.16 to 0.26 µm and `l` 0.2 to 1 µm.
- Put the symmetry axis at x = 0, and every row, tie, via, route and pin either on the axis or as a mirrored pair,
  except the wires that take the pins out to the cell's left and right edges ("Pins"). A net that leaves the row as
  a left and a right half (the shared sources of an A B B A pair) must be joined across the axis, or LVS sees two
  nets.
- Dummy gates at both ends of each row: GatPoly of the fingers' length, 0.18 µm from the row's Activ, each tied
  to its row's rail through a `via_stack` from GatPoly. Left floating, they are floating nets in PEX.
- Check the symmetry before the pin wires go in; the area that differs from the mirror image must be 0:

```python
mirror = pya.ICplxTrans(1.0, 180.0, True, 0, 0)    # mirror about the y axis
sum((pya.Region(top.begin_shapes_rec(li)) ^ pya.Region(top.begin_shapes_rec(li)).transformed(mirror)).area()
    for li in ly.layer_indexes()) * ly.dbu ** 2      # um2
```

## Pins

Pins go on the cell's edges, as the schematic reads (execution contract, rule 12): VDD on top, VSS at the bottom,
inputs on the left, outputs on the right. Tested on a 5-transistor OTA drawn upright (the PMOS mirror under VDD, the
pair and the tail above VSS), its symmetry axis vertical:

- Build the mirror-symmetric core and check it, then read the edges from `top.dbbox()` and add the pin wires. Do not
  turn the finished cell to bring its pins to the sides: the rails turn with them.
- VDD and VSS: labels on the axis, on the top side of the N-well ring and the bottom side of the p+ ring.
- Every other pin: a straight horizontal wire to its edge, between the device rows and over no transistor channel,
  labelled at its end on the edge. On the OTA: INP and INN on Metal3 between the pair and the tail (above the tail's
  Metal2 risers), VBN on Metal2 along its gate bar below the tail, OUT on Metal3 between the two guard rings.
- The wires are the cell's only asymmetry: 7.9 µm² on the OTA, its core 0. They cost 0.3% of its UGF (149.34 to
  148.87 MHz).

## Compact layout

Placement serves the routing, and the routing runs over the transistors (execution contract, rules 11, 13 and 14).
Tested on a 42-transistor gain-boosted folded-cascode OTA in 7 rows: rows set apart for routing channels (1801 µm²,
post-layout UGF 343 MHz), the same rows packed to the front-end rules with Metal3 and Metal4 over them (612 µm²,
355 MHz), each row's fingering balanced and Metal5 added (444 µm², 363 MHz), then Metal2 straps over the rows with
Metal3 risers, NMOS and PMOS rows alternating and the wells tied in the rows (353 µm², 374 MHz full RC and 314 MHz
at SS, 85 °C; 280 vias, 142 of them the terminals' Via1).

- Order the rows by the signal path, each pole-setting node in adjacent rows: on that OTA the fold nodes join the
  NMOS input cascodes to the PMOS sources and cascodes, the mirror node and the output the PMOS cascodes to the
  NMOS cascodes, each booster's NMOS row its PMOS row. With the pair one row further from its cascodes, its
  drains' wires were 2.5 to 3.2 µm longer and the phase margin 1° lower.
- The cell is as wide as its widest row and as tall as its rows with their gate bars and well ties: choose each
  device's finger count (W and L fixed) so that the rows come out about equally wide and a row's devices about
  equally tall, since a short device beside a tall one leaves the difference empty. A mirror-symmetric
  common-centroid pair needs an even finger count per device (2 + 2 or 4 + 4, not 5 + 5).
- Fingering changes the device: the models scale with the finger width, so the same W in other fingers is another
  device. Put the layout's `ng` into the schematic and simulate it again. On the OTA the tail as 8 × 1.0 µm (its
  reference diode's finger width) instead of 4 × 2.0 µm carried 37.4 instead of 40.3 µA and cost 18 MHz of UGF,
  until its W went from 8.0 to 8.56 µm.
- No device near the minimum size: a 0.2 × 0.2 µm transistor matches poorly and leaves a hole in its row. Size it
  to its row's finger width at its W/L where the circuit allows, and simulate again: shorter L moves the currents
  more than W/L says. On the OTA the boosters' devices went from 0.2/0.2, 0.22/0.3 and 0.26/1.0 µm to 1.0/0.2,
  1.0/0.5 and 0.5/1.2 µm (their loads need the long L for the boosters' gain) at 1.2 dB of A0; MC3/MC4 at
  2.0/0.89 µm instead of 1.12/0.5 µm, same W/L, cost 2.8 dB and stayed.
- Units in a row: facing strips of neighbouring units 0.51 µm apart (Activ 0.21 µm), 0.55 µm + `l` beside a dummy
  gate (`Gat.d`). Fingers of equal `w` and `l` whose facing strips share a net abut and share the strip.
- Gate bars 0.3 µm tall, 0.31 µm from their row's diffusion (`Gat.d`, `Cnt.e`), 0.51 µm where a unit's gates
  alternate between two bars (clear of the other gates' end caps by 0.18 µm); facing bars of two rows 0.18 µm
  apart. Neighbouring units whose gates share a net share one bar: one tap instead of one per unit (five became one
  on the OTA's vbn2 row).
- A run of PMOS rows under one pSD rectangle, the bars between included (Activ plus 0.18 µm sideways, 0.3 µm up and
  down): the PCells' own pSD leaves gaps under 0.31 µm between units (`pSD.b`), and so do two rows' across a bar.
- N-well ties: an n+ stripe 0.3 µm tall with a row of contacts and 0.16 µm of Metal1 over them, along a PMOS row's
  side away from its gate bar and 0.33 µm from its Activ (pSD reaches 0.3 µm past the gates, `pSD.i`, and stops
  0.03 µm short of n+, `pSD.d1`). The row's VDD strips drop onto it on Metal1. NWell 0.31 µm around the PMOS
  (`NW.c`) and 0.24 µm around the stripe (`NW.e`), 0.31 µm from NMOS Activ (`NW.d`); an NMOS row's gate bar 0.07 µm
  from the stripe's Activ (`Gat.d`), its taps' Metal1 0.18 µm from the stripe's. One stripe ties a well of two rows
  (`LU.a` allows 20 µm).
- One p+ ring around the cell: 0.21 µm beside the NMOS, 0.24 µm beyond the n-wells (`NW.f`), 0.55 µm beyond the
  outer NMOS rows' diffusion (its pSD 0.3 µm from their gates, `pSD.j`; its Activ and contacts clear of their end
  caps, `Gat.d`, `Cnt.f`). The OTA's VSS rows drop their sources onto it on Metal1. In place of a ring around each
  well type, the ties and the one ring took the OTA from 20.8 to 19.9 µm in height (367 to 353 µm²).
- Routing: Metal2 horizontal on tracks 0.42 µm apart, over each row from 0.165 µm inside its diffusion (a Via1's
  Metal1 pad, 0.21 × 0.29 µm on the 0.16 µm strip, stays on the strip) and along each gate bar and the ring; Metal3
  vertical on a 0.42 µm grid over everything; Metal4 and Metal5 likewise above them. A maze router that charges
  each via as 1.5 µm of wire and Metal4/5 1.6 times Metal2/3 keeps a connection between two rows at four vias.
- Before routing, plan the straps: in each row one track per net for its strips (one strap where they lie within
  2 µm), the strips that reach the fewest tracks first (a short device's), mirrored like the row; and one tap on
  every gate bar. Other nets keep off them. Without that, nets routed first along a short row's two tracks walled
  in later nets' strips, and a pin wire along a bar track covered the other units' taps. Each reservation is 0.72
  µm at least (the minimum area) and grows to whichever side is free: centred, single strips 0.51 to 0.88 µm
  apart did not fit two tracks.
- Minimum areas (`M1.d` 0.09 µm², `M2.d` to `M5.d` 0.144 µm², only at level `regular`): a gate tap's Metal1
  0.45 × 0.21 µm along the bar; every Metal2 to Metal5 piece 0.72 µm long at least.
- A finger's width must be a multiple of 10 nm: the PCell centres its contacts on `w`/2, and at `w="1.375u"` they
  land off the 5 nm grid and bar contacts appear (`CntB`).

## Vias

One minimum cut per change of metal (execution contract, rule 11), drawn as boxes: the `via_stack` PCell's square
pads (0.29 µm) do not fit tracks 0.42 µm apart.

- Via1 to Via4: 0.19 µm cuts, 0.22 µm apart; the metals 0.005 µm around them on a wire's sides and 0.05 µm at its
  ends (`Vn.c`, `M2.c1`), so a 0.2 µm wire holds its cut and ends 0.145 µm past its centre. Metal1 needs 0.01 µm
  around a Via1 (`V1.c`): on a PCell's 0.16 µm strip, a Metal1 pad of 0.21 × 0.29 µm.
- A gate tap: a Cont (0.16 µm with 0.07 µm of poly around it, `Cnt.d`: a 0.3 µm bar holds it) under a Via1, a
  0.3 µm poly pad and Metal1 0.45 × 0.21 µm along the bar.
- Extra cuts load the nodes that set the poles. Tested on a 5-transistor OTA: via columns along every strip and a
  contact strip along the mirror's gate bar added 1.3 fF on the mirror's gate node and 0.4 fF on OUT and cost 0.5%
  of the UGF (149.30 to 148.50 MHz), most of it through the OUT-x coupling across the mirror output's gate and drain
  (Miller).
- PEX mode 2 extracts capacitance only: it shows the metal a via needs, not its lower resistance. For both, run
  `sak-pex.sh -m 3 -t 0 -r 0 -y 0 -w pex_rc <cell>.gds` in the layout's directory (`run_terminal_command`): the
  verify tool's mode 3 keeps extresist's defaults, which leave out nets under 10 Ω end to end and merge resistors
  under 1 Ω. On the OTA the vias cut its nets' resistance 2 to 6 times, worth 0.05 MHz of UGF: at microamps every
  node sits at kilohms.

## Viewing

- `view.zoom_fit()`, `view.zoom_box(pya.DBox(x1, y1, x2, y2))`, `view.max_hier()` (draw every level).
- The `screenshot` action draws every hierarchy level, then restores the view's own setting.
- IHP's standard cells, a model for compact layout: `$PDK_ROOT/$PDK/libs.ref/sg13g2_stdcell/gds/sg13g2_stdcell.gds`
  (netlists: `.../cdl/sg13g2_stdcell.cdl`).

## Pitfalls

- Save with `ly.write(path)`. The top cell's name is the cell name that LVS compares.
- pya makes a getter that has a setter into a property: `view.active_cellview_index`, `view.max_hier_levels`,
  `cv.cell_name`, `cell.name` take no parentheses; `cv.filename()`, `cv.is_dirty()`, `ly.top_cell()` are methods.
- A script that opens a dialog waits for the user, and the request times out: no file dialogs, no menu actions
  (`mw.cm_*`) that ask.

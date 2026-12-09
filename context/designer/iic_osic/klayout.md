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

Placement serves the routing, and the routing runs over the transistors (execution contract, rule 13). Tested on a
42-transistor gain-boosted folded-cascode OTA in 6 rows: rows set apart for routing channels (1801 µm², post-layout
UGF 343 MHz), the same rows packed to the front-end rules with Metal3 and Metal4 over them (612 µm², 355 MHz, its
fold nodes' wiring from 9.7 to 7.2 fF), then each row's fingering balanced and Metal5 added (444 µm², 363 MHz with
the input pair widened from 5.5 to 6.3 µm, which keeps 2% of GBW margin at SS, 85 °C).

- Order the rows by the signal path, each pole-setting node in adjacent rows: on that OTA the fold nodes join the
  PMOS sources, the PMOS cascodes and the NMOS input cascodes, the mirror node the PMOS and NMOS cascodes, the input
  pair's drains the input cascodes. With the pair one row further from its cascodes, its drains' wires were 2.5 to
  3.2 µm longer and the phase margin 1° lower.
- The cell is as wide as its widest row and as tall as its rows with their gate bars and levels: choose each
  device's finger count (W and L fixed) so that the rows come out about equally wide and a row's devices about
  equally tall, since a short device beside a tall one leaves the difference empty. On the OTA the input pair went
  from 4 fingers of 2.75 µm to 20 of 0.55 µm and the PMOS sources from 8 × 3.75 to 12 × 2.5 µm. A mirror-symmetric
  common-centroid pair needs an even finger count per device (2 + 2 or 10 + 10, not 5 + 5).
- Fingering changes the device: the models scale with the finger width, so the same W in other fingers is another
  device. Put the layout's `ng` into the schematic and simulate it again. On the OTA the tail as 8 × 1.0 µm (its
  reference diode's finger width) instead of 4 × 2.0 µm carried 37.4 instead of 40.3 µA and cost 18 MHz of UGF,
  until its W went from 8.0 to 8.56 µm.
- Units in a row: facing strips of neighbouring units 0.51 µm apart (Activ 0.21 µm), 0.55 µm + `l` beside a dummy
  gate (`Gat.d`). Fingers of equal `w` and `l` whose facing strips share a net abut and share the strip.
- Gate bars 0.3 µm tall, 0.36 µm from their row's diffusion (0.18 µm clear of the other gates' end caps), facing
  bars of two rows 0.18 µm apart: 1.5 µm from diffusion to diffusion. Contact a bar over one of its gates, not
  beyond the unit's end, where the contact takes width.
- A PMOS row under one pSD rectangle (its Activ plus 0.18 µm sideways, 0.3 µm up and down): the PCells' own pSD
  leaves gaps under 0.31 µm between units (`pSD.b`).
- Guard rings: 0.21 µm from the outermost device sideways; a PMOS row's Activ 0.48 µm from the n-well ring's centre
  line (its pSD reaches 0.3 µm and stays 0.09 µm from the ring's contacts, `Cnt.g1`); the p+ ring's and the n-well
  ring's facing sides 0.9 µm apart, centre to centre (the n-well ring's NWell reaches 0.35 µm outside it and stays
  0.24 µm from p+ Activ, `NW.f`, which only level `regular` checks).
- Routing: Metal2 only vertical, over a strip and inside its row; Metal3 horizontal on levels 0.42 µm apart over the
  rows and over the gate bars, a gate's landing on its bar's level; Metal4 vertical on a 0.5 µm grid; Metal5 on the
  Metal3 levels where Metal3 is taken. Before routing, keep one landing per bar for its own net: nets routed first
  along a bar's level can cover them all. A row short of levels shows as a terminal left with no free landing: give
  that row the extra level. Moving the sensitive nets' runs from Metal3 to Metal5, at the same lengths, cost the OTA
  0.7° of phase margin.
- Minimum areas (`M1.d` 0.09 µm², `M2.d` to `M5.d` 0.144 µm², only at level `regular`): a via stack's pads alone
  fail them. Gate taps: Metal1 0.45 × 0.21 µm and Metal2 0.72 × 0.2 µm, along the bar; Metal2 drops at least 0.5
  µm long at 0.29 µm; a Metal3 landing covers a whole 0.5 µm column interval; a dogbone strip (`w` under 0.3 µm)
  a Metal1 pad of 0.29 × 0.4 µm; a route that steps from Metal3 to Metal5 at one node a Metal4 pad of 0.29 × 0.5 µm
  toward a level no other net uses in that column.
- A finger's width must be a multiple of 10 nm: the PCell centres its contacts on `w`/2, and at `w="1.375u"` they
  land off the 5 nm grid and bar contacts appear (`CntB`).

## Vias

Vias cost nothing, but the metal they land on can (execution contract, rule 11). The `via_stack` PCell draws arrays
(`vn_columns` × `vn_rows`) with every enclosure: contacts on a 0.34 µm pitch, Via1 on 0.41 µm. Tested on a
5-transistor OTA:

- A strip that carries current (a tail, a rail): one column of `n = int((length + 0.12) / 0.41)` Metal1-Metal2 vias
  along the whole strip, 0.41 n - 0.12 µm long and 0.21 µm wide (9 on a 4 µm strip), with the Metal2 above covering
  the whole column.
- A strip of a high-impedance signal node (an amplifier's output, a current mirror's gate node): only the vias
  where the routing's Metal2 meets it, a `vn_rows=2` stack at its end, and one GatPoly-Metal2 stack where a riser
  crosses a gate bar, with no contact strip along the bar. On the OTA, full columns on every strip and a contact
  strip along the mirror's gate bar added 1.3 fF on x (the mirror's gate node) and 0.4 fF on OUT and cost 0.5% of
  the UGF (149.30 to 148.50 MHz), most of it through the OUT-x coupling across the mirror output's gate and drain
  (Miller). With full columns on the tail only, the UGF is 149.34 MHz.
- On the end of a gate of `l="1u"`: a GatPoly stack of 3 columns by 2 rows below the finger (poly pad
  0.98 × 0.64 µm). On the OTA's inputs it costs nothing in an open-loop testbench, whose ideal sources drive them;
  in a circuit, input capacitance loads the driver. Along a poly bar not on a high-impedance signal node: one row
  of as many columns as the bar holds (17 fit on a 5.8 µm bar).
- Metal1 wider than 0.3 µm that runs more than 1 µm alongside another Metal1 shape needs 0.22 µm from it, not
  0.18 µm (DRC `M1.e`): the wide pad of a large array is such a shape.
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

# Verification with verify

`verify` runs the PDK's decks through IIC-OSIC-TOOLS' sak scripts (`sak-drc.sh`, `sak-lvs.sh`, `sak-pex.sh`).
Paths are relative to `work_dir` (default `/foss/designs`) or absolute; results go to `out_dir`, by default
`drc_<cell>`, `lvs_<cell>` or `pex_<cell>` inside `work_dir`. On a failure the reply quotes the script's `[ERROR]`
lines and names its log.

## DRC

`verify(action='drc', layout='<cell>.gds', engine='klayout', level='macro')`

- `engine`: `klayout` (IHP's sign-off deck), `magic`, `both`, or `gdscheck`.
- `level`: `precheck` (the core front- and back-end rules), `macro` (default: adds off-grid, pin and zero-area
  checks), `regular` (adds IHP's maximal deck, chip-level density and antenna). Only `regular` checks the minimum
  metal areas (`M1.d` to `M5.d`) and IHP's extra NWell and pSD rules (`NW.c`, `NW.f`, `pSD.b` to `pSD.e`): sign a
  cell off there, except its density findings (`AFil.g`, `M1.j` to `M5.j`, `TM1.c`, `TM2.c`), which only a chip's
  fill meets. Tested: a cell clean at `macro` had 23 minimum-area violations at `regular`.
- The reply lists each violated rule with its description, its count and marker locations (cell, box in µm).
- `show=True` opens the layout in KLayout and the report in its marker browser, where selecting a marker shows it;
  or zoom there with the klayout tool, `view.zoom_box(pya.DBox(x1, y1, x2, y2))`, and take a screenshot.
- A usual first finding on a new cell: `LU.b` (latch-up), an NMOS farther than 20 µm from a substrate tie. Every
  NMOS needs a `ptap1` near it and every PMOS an `ntap1` in its N-well, tied to the supply nets.

## LVS

`verify(action='lvs', layout='<cell>.gds', schematic='<cell>.sch', cell='<cell>', engine='klayout')`

- `schematic`: the xschem `.sch` of the cell (best: the script netlists it for each engine), a CDL netlist for
  `klayout`, a SPICE netlist for `magic` (Magic+Netgen), or Verilog. `both` runs both engines; give it the `.sch`,
  since a netlist suits only one engine and the script skips the other.
- `cell` is the layout's top cell and the schematic's subcircuit. Port names must match the layout's labels
  (text layer of the metal, guide `klayout`).
- The reply: `match` or `MISMATCH`, devices and nets on each side, the unmatched nets, devices and pins.
- Do not name the cell like a PDK library cell (`sg13g2_*`): the netlist is read with IHP's standard-cell library,
  and a second definition stops KLayout's run.
- A device parameter that differs (W, L), or a wrong connection, shows only as unmatched nets around the device when
  the device counts agree. The cross-reference names the devices; run in the klayout tool (tested):

```python
db = pya.LayoutVsSchematic()
db.read("<work_dir>/<out_dir>/<cell>.klayout.lvs/<cell>.lvsdb")
xref = db.xref()
def describe(dev):
    return dev and dev.expanded_name() + " " + " ".join(
        f"{p.name}={dev.parameter(p.id()):.3g}" for p in dev.device_class().parameter_definitions() if p.name in ("W", "L"))
[(str(d.status()), describe(d.first()), describe(d.second()))
 for c in xref.each_circuit_pair() for d in xref.each_device_pair(c) if d.status() != pya.NetlistCrossReference.Match]
```

  It returns pairs such as `('MatchWithWarning', '$2 L=0.13 W=1.12', 'P0 L=0.13 W=0.84')`: layout device, then
  schematic device.
- `show=True` loads the `.lvsdb` into KLayout's netlist browser.

## PEX

`verify(action='pex', layout='<cell>.gds', engine='magic', mode=1)`

- The cell is the layout file's name: sak-pex.sh takes it from there, so name the file after its top cell.
- `engine`: `magic` or `kpex` (KLayout-PEX). For `kpex`, `schematic` (a SPICE or CDL netlist) is what it checks
  the devices and ports against, and it takes the port order from it.
- `mode`: 1 capacitances to ground, 2 coupling capacitances, 3 full RC.
- The reply names the extracted netlist, `<out_dir>/<cell>.pex.spice`, and counts its elements. Its `.subckt`
  has the cell's name and ports; Magic orders the ports its own way, so read the line before you connect it in a
  testbench (guide `ngspice`).
- Magic names the nets without a label by a coordinate (`a_n2838_0#`). To learn which parasitic costs a
  specification, name them: match the extracted devices to the schematic's by model, `l` and `w` per finger, from
  the ports inwards, each terminal named once every matching finger agrees on it. Then sum each net's
  capacitances, add them to the schematic as capacitors to ground, and drop one net at a time. Tested on a
  gain-boosted folded cascode (84 fingers, 29 nets, every net named): the grounded copy reproduced the extracted
  UGF within 6% and the phase margin within 0.4°, but not the settling, which also turns on the coupling
  capacitances between signal nets.

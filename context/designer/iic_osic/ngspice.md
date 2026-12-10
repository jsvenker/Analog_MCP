# ngspice with the SG13G2 models

## Models

At start ngspice reads the PDK's `.spiceinit` (in `$SPICE_USERINIT_DIR`): it loads the OSDI device models (PSP103
MOSFETs, r3_cmc resistors, MOS varactors, MOM capacitors) and puts the model folder
`$PDK_ROOT/$PDK/libs.tech/ngspice/models` and the standard-cell netlists on `sourcepath`. So a netlist names a
corner by file name only, one line per device family it uses:

| Devices | Line | Sections |
|---|---|---|
| LV MOS (`sg13_lv_*`) | `.lib cornerMOSlv.lib mos_tt` | `mos_tt` `mos_ss` `mos_ff` `mos_sf` `mos_fs`, each also `_mismatch`; `mos_tt_stat` |
| HV MOS (`sg13_hv_*`) | `.lib cornerMOShv.lib mos_tt` | as LV MOS |
| npn HBT (`npn13G2*`) | `.lib cornerHBT.lib hbt_typ` | `hbt_typ` `hbt_bcs` `hbt_wcs`, each also `_mismatch`; `hbt_typ_stat` |
| Resistors | `.lib cornerRES.lib res_typ` | `res_typ` `res_bcs` `res_wcs`, each also `_mismatch`; `res_stat` |
| MIM capacitors | `.lib cornerCAP.lib cap_typ` | `cap_typ` `cap_bcs` `cap_wcs`, each also `_mismatch`; `cap_typ_stat` |

Diodes: `cornerDIO.lib`; MOS varactors: `cornerMOSCAP.lib` (same folder). One deck per corner: copy it with the
section changed.

## Batch runs

`ngspice(action='run_script', file_path=<netlist>, work_dir=<folder>)` runs `ngspice -b`, logs to
`<netlist stem>.log` next to the netlist, and returns the errors, the measurements (every `name = value` line:
`.meas` results and `meas` commands in a `.control` block) and the end of the log. Relative output files
(`write x.raw`) land in `work_dir`.

A `.control` block makes the deck self-contained (tested on an inverter):

```
.control
save all
dc VIN 0 1.2 0.005
meas dc vm when v(out)=v(in)
let gain = deriv(v(out))
meas dc gain_min min gain
write inv.raw
.endc
```

For a testbench drawn in xschem, the `.lib` lines and this block go in `code_shown` symbols (guide `xschem`), and
the netlist xschem writes is the deck.

## Waveforms

`ngspice(action='visualize_waveforms', file_path=<.raw>, layout=[{"pane_title": "Transfer", "signals":
["v(out)", "v(in)"]}, {"pane_title": "Supply", "signals": ["i(vdd)"]}])` draws each pane as a subplot and returns the
image; without `layout`, the voltages, then the currents, 8 to a pane (6 panes at most). A file with several plots
(an operating point first, say) is drawn from its first plot of more than one point. The reply names the plot, the x
axis and the file's traces. AC results plot in dB over a log frequency axis; a DC sweep's x axis is its sweep
variable. Trace names are lower case: `v(<net>)`, `i(<source>)`.

## Interactive

`start_interactive` loads a netlist into `ngspice -p` (its `.control` block runs) and keeps it loaded;
`run_interactive` sends commands, one per line, and returns their output; `stop_interactive` ends the session.

- Device names are lower case in interactive commands: `dc vin 0 1.2 0.01`, `alter vin dc=0.6`, `op`,
  `print v(out) i(vdd)`, `meas dc vm when v(out)=v(in)`. `dc VIN ...` fails with "not in the circuit".
- `plot v(out)` opens ngspice's plot window on the user's display; for an image you can see, `write` a raw file
  and use `visualize_waveforms`.
- One session at a time, and `run_script` needs it stopped first.
- A command still running at its `timeout` returns what it has printed; the rest comes with the next command. A
  command sent while ngspice is busy waits behind the running one.
- `quit` ends the session: send it alone (or use `stop_interactive`), never among other lines.
- If ngspice exits or crashes, the command that was running reports it; later commands are refused, never sent to
  the shell. `start_interactive` starts a new session.

## Post-layout

`verify` PEX writes the extracted subcircuit (guide `verification`). `.include` it in the testbench in place of the
schematic's subcircuit and connect it by port name: read its `.subckt` line and give each port its net. The order
differs between the PEX engines and, with Magic, between layouts of one cell: it changed when an OTA's pin labels
moved from Metal3 to Metal2, and the testbench that kept the old order measured -13.8 dB instead of 85 dB.

## Open-loop gain

An amplifier with 80 dB or more of open-loop gain will not hold its operating point in an open-loop testbench: its
input offset drives the output to a rail. Close the loop for DC only, with an inductor from the output to the
inverting input and a capacitor from that input to ground, and measure the gain well above their corner:

```
Vsh fb out 0.1     ; the output's DC level: the inverting input's, less 0.1 V
Lfb fb inn 1G
Cfb inn 0 1
.control
ac dec 100 1 10G
meas ac a0 find vdb(out) at=10
.endc
```

Tested on a gain-boosted folded cascode of 86 dB: the operating point is the closed loop's, the AC response the
open loop's from 1 Hz up.

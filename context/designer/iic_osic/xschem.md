# xschem through the bridge

`xschem(action='run', command=<Tcl>)` runs Tcl inside the live xschem, with its whole `xschem ...` command API
(xschem manual, "Tcl commands": https://xschem.sourceforge.io/stefan/xschem_man/developer_info.html). What the script
prints with `puts` comes back, then `RESULT: <value of its last command>`. The interpreter persists: procs and
variables you define stay for later requests.

Actions: `start` (opens `file_path` if given), `open` (loads `file_path`; refused while the open schematic has
unsaved changes, and for a file that does not exist: a new schematic is `xschem clear force`, then `xschem saveas
<path>`), `status` (schematic, modified, netlist_dir, instances), `screenshot` (PNG of the schematic, as an image; a
selection stays selected), `stop` (closes xschem: unsaved changes are lost), `run_terminal_command` (shell command
in the design folder).

## Drawing a schematic

Draw schematics without a window (README rule 2): write the `.sch` file with a script, or run Tcl with `xschem -x -q
--script <file.tcl>` from the design folder, and render the sheets to look at them (below). The live editor and its
commands (further down) are for working on a schematic with the user.

A schematic is drawn for a person to read (README rules 15 to 17): arranged as the textbooks draw that architecture,
supplies on top, ground at the bottom, inputs left, outputs right, devices joined by wires. Coordinates are xschem
units (grid 10); y grows downward. A net is the wires and pins that touch, a wire's end on another wire joining it
(a T, drawn with a dot), plus every label of the same `lab` (`lab_pin`, `ipin`, `opin`, `iopin`). Two wires that
only cross do not connect.

- IHP's MOSFET symbols, placed at (x, y): NMOS drain (x+20, y-30), source (x+20, y+30); PMOS source (x+20, y-30),
  drain (x+20, y+30); gate (x-20, y); bulk (x+20, y). Flip 1 mirrors them about x. A device whose source is on its
  rail gets a wire from bulk to source; any other bulk a short stub with a VDD or VSS label.
- Resistors (`rppd`, `rhigh`) P (x, y-30), M (x, y+30); `cap_cmim` c0 (x, y-30), c1 (x, y+30). Rotation 1 turns them
  horizontal with P or c0 at (x+30, y).
- `hide_texts=true` on an instance hides its symbol's texts (name, W, L): then write the name beside the device and
  the sizes in a table, so that no text sits on a wire.
- Name every node a reader or a testbench cares about with a label on its wire: an unnamed net becomes `net<n>` in
  the netlist.

A wired CMOS inverter cell (tested: its netlist is `XMP0 Y A VDD VDD sg13_lv_pmos ...` and `XMN0 Y A VSS VSS
sg13_lv_nmos ...`):

```
v {xschem version=3.4.8RC file_version=1.3}
G {}
K {}
V {}
S {}
E {}
C {sg13g2_pr/sg13_lv_pmos.sym} 0 -60 0 0 {name=MP0 l=0.13u w=1.12u ng=1 m=1 model=sg13_lv_pmos spiceprefix=X}
C {sg13g2_pr/sg13_lv_nmos.sym} 0 60 0 0 {name=MN0 l=0.13u w=0.74u ng=1 m=1 model=sg13_lv_nmos spiceprefix=X}
N -100 -140 20 -140 {}
N 20 -140 20 -90 {}
N 20 -90 20 -60 {}
N 20 -30 20 30 {}
N 20 60 20 90 {}
N 20 90 20 140 {}
N -100 140 20 140 {}
N -20 -60 -20 60 {}
N -100 0 -20 0 {}
N 20 0 100 0 {}
C {iopin.sym} -100 -140 0 1 {name=p3 lab=VDD}
C {iopin.sym} -100 140 0 1 {name=p4 lab=VSS}
C {ipin.sym} -100 0 0 0 {name=p1 lab=A}
C {opin.sym} 100 0 0 0 {name=p2 lab=Y}
```

Border pages and hierarchy (README rules 16 and 17): place `common/border_a3.sym` or `common/border_a4.sym` at
(0, 0) with `title=`, `cell=`, `project=`, `pdk=`, `owner=`, `drawn=`, `date=`, `sheet=`, `rev=` and draw inside its
frame; a sub-block is a `.sch` of its own with a `.sym` beside it (`K {type=subcircuit format="@name @pinlist
@symname" template="name=x1"}`, one `B 5` box per pin named as the sub-block's `ipin`/`opin`/`iopin`). The design
folder's `xschemrc` makes `common/` and `<design>/` symbols resolve:

```
source /headless/.xschem/xschemrc
append XSCHEM_LIBRARY_PATH :/foss/designs
```

Netlist and look, from the design folder (its `xschemrc` applies): `xschem -x -q -n -s -o netlist <cell>.sch`
writes `netlist/<cell>.spice`, the sub-blocks as `.subckt`s; a Tcl script with `xschem load <cell>.sch` and
`xschem print svg <file.svg> <w> <h> <x1> <y1> <x2> <y2>` exports a page, which `cairosvg` (in the container)
turns into a PNG once the lines are thickened (`stroke-width: 2.2` in the SVG's styles). Compare the netlist,
flattened, with the one that was simulated before calling the schematic done (README rule 17).

The live editor's commands:

- `xschem clear force`: a new, empty schematic (discards the open one without asking).
- `xschem instance <symbol> <x> <y> <rot> <flip> [<properties>]`: properties as `key=value` pairs, a value with
  spaces in double quotes. Without properties the symbol's template applies (guide `devices`).
- `xschem instance_pins <inst>` lists the pin names; `xschem instance_pin_coord <inst> name <pin>` returns
  `{<pin>} <x> <y>`.
- `xschem wire <x1> <y1> <x2> <y2>`.
- `xschem getprop instance <inst> [<key>]`, `xschem setprop instance <inst> <key> <value>`,
  `xschem get instances` (the count), `xschem instance_list` (name, symbol and type of each).
- `xschem unselect_all`, `xschem select instance <inst>`, then `xschem delete`.
- `xschem save`, `xschem saveas <path>`, `xschem get schname`, `xschem get modified`.
- `xschem load <path>` replaces the open schematic without asking: its unsaved changes are lost, so save first.
  The `open` action refuses while there are unsaved changes; `xschem set_modify 0` clears the flag when you mean
  to drop them.

Ports of a cell: `devices/ipin.sym`, `devices/opin.sym`, `devices/iopin.sym` with `lab=<port>`; the cell's
subcircuit gets them as its ports, and LVS compares them with the layout's labels.

## Testbench and netlist

- Sources: `devices/vsource.sym` (pins `p` `m`; `value=1.2`, `value="dc 0 ac 1"`,
  `value="pulse(0 1.2 0 10p 10p 1n 2n)"`), `devices/isource.sym`. Ground: `devices/gnd.sym` or any label with
  `lab=0`.
- The cell in a testbench: its symbol, or label the testbench's nets and draw the devices there.
- Simulator text goes in `devices/code_shown.sym` with `only_toplevel=true value="..."`: the model `.lib` lines,
  and a `.control` block (guide `ngspice`). Escape the value's double quotes inside a Tcl string:
  `"name=MODELS only_toplevel=true value=\".lib cornerMOSlv.lib mos_tt\""`. A multi-line value is a Tcl string
  with newlines.
- Netlist: `set ::netlist_dir /foss/designs/<design>/simulation; file mkdir $::netlist_dir; xschem netlist`
  writes `<schematic name>.spice` there (with `netlist_dir` empty: `~/.xschem/simulations`). Read it back to check
  it: `puts [exec cat $::netlist_dir/<name>.spice]`.
- IHP's testbenches are worth copying: `$PDK_ROOT/$PDK/libs.tech/xschem/sg13g2_tests/` (`dc_lv_nmos.sch`,
  `dc_logic_not.sch`, `ac_hbt_13g2.sch`, ...).

## Pitfalls

- A label placed right on a pin connects too, but its text covers the symbol: join pins with wires and put labels
  on wires.
- IHP's device symbols carry `spiceprefix=X` (their models are subcircuits), so their netlist lines start with
  `X`: keep it.
- Script errors leave xschem as it was at the failing command: check `xschem get instances` or a screenshot
  before running the fixed script again, or start over with `xschem clear force`.
- xschem keeps schematics in tabs (IHP's setup turns them on): `xschem new_schematic create {} <path>` opens a file
  in a new tab. Opening a file that is already open asks in a modal dialog, which holds up every request until
  the user answers it.

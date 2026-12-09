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

Coordinates are xschem units (grid 10); y grows downward. A net is the wires and pins that touch, joined with every
label of the same `lab` (`lab_pin`, `ipin`, `opin`, `iopin`). So: place a device, ask where its pins are, draw a
short wire from each pin and put a net label at its end; the nets follow from the names. Example (a CMOS inverter
cell, tested):

```tcl
proc last_inst {} { xschem getprop instance [expr {[xschem get instances] - 1}] name }
# A short wire from each pin and a net label at its end: {pin net dx dy ...}
proc wire_label {inst specs} {
	foreach {pin net dx dy} $specs {
		lassign [xschem instance_pin_coord $inst name $pin] - x y
		xschem wire $x $y [expr {$x + $dx}] [expr {$y + $dy}]
		xschem instance devices/lab_pin.sym [expr {$x + $dx}] [expr {$y + $dy}] 0 [expr {$dx < 0}] "name=l[incr ::lab] lab=$net"
	}
}
set ::lab 0
xschem clear force
xschem instance sg13g2_pr/sg13_lv_pmos.sym 0 -60 0 0 {name=MP0 l=0.13u w=1.12u ng=1 m=1 model=sg13_lv_pmos spiceprefix=X}
wire_label [last_inst] {S VDD 40 0 B VDD 40 0 G A -40 0 D Y 40 0}
xschem instance sg13g2_pr/sg13_lv_nmos.sym 0 60 0 0 {name=MN0 l=0.13u w=0.74u ng=1 m=1 model=sg13_lv_nmos spiceprefix=X}
wire_label [last_inst] {D Y 40 0 B VSS 40 0 G A -40 0 S VSS 40 0}
xschem instance devices/ipin.sym -200 0 0 0 {name=p1 lab=A}
xschem instance devices/opin.sym 200 0 0 0 {name=p2 lab=Y}
xschem instance devices/iopin.sym -200 -120 0 0 {name=p3 lab=VDD}
xschem instance devices/iopin.sym -200 120 0 0 {name=p4 lab=VSS}
file mkdir /foss/designs/inv
xschem saveas /foss/designs/inv/inv.sch
xschem zoom_full
```

The commands:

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

- A label placed right on a pin connects too, but its text covers the symbol; a wire stub keeps the drawing
  readable.
- IHP's device symbols carry `spiceprefix=X` (their models are subcircuits), so their netlist lines start with
  `X`: keep it.
- Script errors leave xschem as it was at the failing command: check `xschem get instances` or a screenshot
  before running the fixed script again, or start over with `xschem clear force`.
- xschem keeps schematics in tabs (IHP's setup turns them on): `xschem new_schematic create {} <path>` opens a file
  in a new tab. Opening a file that is already open asks in a modal dialog, which holds up every request until
  the user answers it.

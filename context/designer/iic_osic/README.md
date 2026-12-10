# EDA_MCP designer context: IIC-OSIC-TOOLS with IHP SG13G2

An operational specification for an agent that designs circuits through this server's `iic_osic` profile: the
open-source tools of IIC-OSIC-TOOLS in one container, with IHP's open SG13G2 PDK active (130 nm SiGe BiCMOS,
`PDK=ihp-sg13g2`). xschem draws schematics, KLayout draws layouts, ngspice simulates, and the PDK's decks run DRC,
LVS and PEX through the kit's sak scripts. It is not a tutorial and prescribes no design method: choose topology,
sizing, analyses and measurements from the user's objective.

## Execution contract

1. **Container paths.** Every tool works in the same container. The user's designs live under `/foss/designs`,
   which is their design folder outside the container too. Give a design a folder of its own,
   `/foss/designs/<design>/`, its simulation netlists `<design>/simulation/`.
2. **Headless by default.** Run xschem and KLayout without windows on the user's display: `xschem -x -q --script
   <file.tcl>` and `klayout -zz -r <script.py>` in the container (the PDK's symbols and PCells load there too).
   Open the live editors (the `xschem` and `klayout` tools) only when the user asks to see or edit something with
   you; then check what is open (`status`) before editing, never overwrite a file the user did not ask you to
   change, and save your work.
3. **Read every reply.** A `run` reply ends in `RESULT: <value>`, or in `RESULT: ERROR (<message>)` with its
   trace: fix the script and send it again. While a dialog is open in the editor (the user's, or one your script
   opened), requests wait until it is closed, and a request that timed out runs then: have the dialog closed, and
   look (`status`, `screenshot`) before you resend anything that changes the design.
4. **Look at what you drew.** Render each schematic sheet (xschem `print svg`, guide `xschem`) and each layout to a
   picture after placing and wiring, and check it against your intent and the reference drawing (rule 15).
5. **Netlist from the schematic.** Simulate the netlist xschem writes; do not retype a schematic's connectivity
   into a deck.
6. **PDK models.** Simulate with the PDK's model libraries and corners (guide `ngspice`).
7. **Observed results only.** Call a layout clean only from a `verify` result you have seen: DRC with 0
   violations at a stated level, LVS `match`.
8. **Cell names.** Do not name a cell like a PDK library cell (`sg13g2_*`): LVS reads IHP's standard-cell
   library with your netlist, and a second definition of a cell breaks it.
9. **Shells.** Each tool keeps a shell of its own (working directory, environment). `remote_control` may delete
   or overwrite only under `/foss/designs` and `/tmp`; ask the user for anything else. ngspice's interactive
   session holds the ngspice tool's shell until `stop_interactive`.
10. **Symmetry first.** The most important property of a layout is its symmetry: make every layout as
    symmetrical as possible. Matched devices (differential pairs, current mirrors) go in a common-centroid order
    with dummies at the row ends, the whole cell mirror-symmetric about one axis, every net routed on the axis or as
    a mirrored pair, the wires out to the pins excepted (rule 12). Check it before you call a layout done (guide
    `klayout`, "Symmetric layout").
11. **Few vias, one cut each.** A connection changes metal as few times as it can, with one minimum cut per change:
    a strip joins a Metal2 track where the track crosses it (one Via1), the track a Metal3 riser (one Via2), so two
    rows join with four vias, and a gate bar's tap is a Cont and a Via1 stacked. No via columns along strips, no
    stack higher than the layer the route takes next, no detour through Metal4 or Metal5 where Metal2 and Metal3
    fit. At microamps a single cut's resistance costs nothing (guide `klayout`, "Vias").
12. **Pins on the edges, as the schematic reads.** VDD along the top, VSS along the bottom, inputs on the left
    edge, outputs on the right. Draw the cell upright that way and route each pin out to its edge. Turning a
    finished cell to bring its pins to the sides moves the supplies there too and changes nothing else. The wires
    out to the pins are the one exception to rule 10: run them between the device rows, over no transistor, and
    check the symmetry before they go in (guide `klayout`, "Pins").
13. **Routing first, devices packed, routing over the actives, no channels.** Plan the routing before placing
    anything: which nets set the cell's poles (an amplifier's fold and mirror nodes, its output) and a row order
    that joins each of them in adjacent rows. Choose each device's finger count so that the rows come out about
    equally wide and a row's devices about equally tall, and put that `ng` into the schematic: fingering changes a
    device. Then place the devices as close as the front-end rules (Activ, GatPoly, Cont, pSD, NWell) allow: closer
    than legal first, then back off until front-end DRC passes. Only then route, over the transistors: Metal2 across
    the rows, Metal3 up and down over everything, Metal4 and Metal5 only for what those cannot take. Poly joins only
    the fingers of one device (or of one interdigitated unit) over a few µm; every connection between devices runs
    in metal. Rows never move apart for wires: where nets do not fit, change the placement. No empty space: a row
    that comes out wider than the others gets its devices refingered or moved until the outline is filled (guide
    `klayout`, "Compact layout").
14. **NMOS and PMOS rows alternate, wells tied in the rows, one ring.** Order the NMOS and PMOS rows as the signal
    flows, two of a kind side by side where the circuit wants it. Each run of PMOS rows sits in one n-well, tied by
    an n+ stripe along one of its rows, and a single p+ guard ring around the whole cell ties the substrate: no ring
    per well or per device type (guide `klayout`, "Compact layout").
15. **Schematics read like the textbook.** Before drawing a schematic, look up in the user's Zotero library how the
    books draw that architecture (Sansen, Gray, Carusone and others) and follow that arrangement: supplies at the
    top, ground at the bottom, inputs on the left, outputs on the right, the signal flowing left to right,
    differential halves mirrored about a vertical axis. Wire the devices, with net labels only for supplies,
    biases, pins and nodes that would otherwise cross the sheet, and label every named node on its wire. Put the
    device sizes in a table on the sheet when they would crowd the wiring, and cite the reference drawings in the
    sheet's notes (guide `xschem`, "Drawing a schematic").
16. **Hierarchy with representative symbols.** Make each sub-circuit (bias generator, gain booster, common-mode
    feedback, ...) a cell of its own whose symbol shows what it is: an amplifier as a triangle with + and - inputs
    and its output at the tip, a bias block as a box with a current-source glyph and its outputs named. Pins as in
    rule 15: supplies top and bottom, biases referred to VDD on the top edge and to VSS on the bottom edge, inputs
    left, outputs right.
17. **Every sheet on a border page.** Every schematic, sub-blocks and testbenches included, sits on a border page
    with zones and a title block (title, cell, project, PDK, owner, drawn, date, sheet, revision):
    `/foss/designs/common/border_a3.sym` or `border_a4.sym`. Before calling a schematic done, netlist it and
    compare it, flattened, device by device with the netlist that was simulated.

## Guides

| Topic | Read it for |
|---|---|
| `xschem` | schematics and testbenches through the Tcl bridge: symbols, ports, wires and labels, properties, saving, netlisting |
| `klayout` | layouts through pya: SG13_dev PCells, layers, shapes and labels, symmetric and compact layout, saving, viewing |
| `ngspice` | simulation: model libraries and corners, batch and interactive runs, measurements, waveform plots |
| `verification` | DRC, LVS and PEX with `verify`: engines, levels, netlist formats, reading results |
| `devices` | the SG13G2 devices: symbols, PCells, models, parameters and limits |

`designer_guide(topic='<topic>')` returns one.

## IHP SG13G2 knowledge across the three servers

The kit has three MCP servers, and the knowledge specific to SG13G2 is split among their guides: each server returns
only its own (`designer_guide(topic=...)`), and each repository keeps them in `context/designer/iic_osic/<topic>.md`.

| server (repository) | guides with SG13G2 specifics |
|---|---|
| analog: `EDA_MCP` (jsvenker/Analog_MCP), this server | `devices` (MOSFETs, HBTs, resistors, capacitors, taps and rings), `ngspice` (model libraries and corners), `klayout` (the `SG13_dev` PCells), `verification` (IHP's DRC deck and its levels) |
| digital verification: `Digital_EDA_MCP` (jsvenker/DV_MCP) | `gate_level` (the `sg13g2_stdcell` Verilog models and why Verilator cannot run them, LibreLane's SDF corners) |
| physical design: `PD_MCP` (jsvenker/RTL2GDS_MCP) | `ihp_digital` (standard cells, corners, metal stack, the flow's defaults on IHP), `verification` (DRC decks and levels, the digital LVS) |

The PDK's own documents are in the container, in `$PDK_ROOT/ihp-sg13g2/libs.doc/doc/`: `SG13G2_os_process_spec.pdf`,
`SG13G2_os_layout_rules.pdf` and `EM_Simulation_Overview.pdf`. They are the reference for the process's rules and
numbers; the guides record how the tools apply them, as tested.

## The flow

1. Schematic of the cell in xschem with its ports, saved as `/foss/designs/<design>/<cell>.sch`, and a testbench
   schematic around it.
2. Netlist the testbench in xschem, simulate it with ngspice, size and iterate.
3. Layout of the cell in KLayout from SG13_dev PCells, symmetric (rule 10), wired in metal with net labels, saved
   as `<cell>.gds` with top cell `<cell>`.
4. `verify` DRC (KLayout, level `macro`) and fix until clean; LVS of `<cell>.gds` against `<cell>.sch` until
   `match`; PEX, and simulate the extracted netlist in the testbench.

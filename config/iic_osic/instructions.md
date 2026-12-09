EDA_MCP for the open-source IC design kit of IIC-OSIC-TOOLS, with IHP's SG13G2 130 nm SiGe BiCMOS PDK (ihp-sg13g2) active.

- Every tool works in one container: paths are container paths, designs live under /foss/designs (the user's design folder).
- xschem and klayout drive the editors live: their windows are on the user's display, and your Tcl (xschem) or Python with pya (klayout) runs inside them. They start on first use. Save your work in them; the user may be editing alongside.
- ngspice simulates with the PDK's models; verify runs DRC, LVS and PEX with the PDK's decks; remote_control runs shell commands and reads and writes files (destructive commands only under /foss/designs and /tmp).
- Read designer_guide() before designing: it indexes the guides for each tool and for the SG13G2 devices.

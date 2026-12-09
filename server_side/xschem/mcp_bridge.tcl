# EDA_MCP bridge for xschem: what server_side/virtuoso/MCP_setup.il is for Virtuoso.
# Loaded into a running xschem with: xschem --command {source mcp_bridge.tcl}
#
# The MCP server writes each Tcl script into $dir/<id>.req and its id into the FIFO $dir/command, one per line (a
# line that short is written whole or not at all). This xschem evaluates each script at global level, with every
# xschem command at hand, and writes $dir/<id>.out: what the script printed (stdout, stderr), then "RESULT: <value>",
# or "RESULT: ERROR (<message>)" followed by the Tcl error trace. $dir is $env(MCP_BRIDGE_DIR), else
# /tmp/eda_mcp/xschem.

namespace eval ::mcp {
	variable dir [expr {[info exists ::env(MCP_BRIDGE_DIR)] ? $::env(MCP_BRIDGE_DIR) : "/tmp/eda_mcp/xschem"}]
	variable chan ""
	variable captured ""
	# The depth of [info frame] in a handler called by the main event loop; deeper is a nested loop
	variable base_frame 1000
}

proc ::mcp::slurp {path} {
	set f [open $path r]
	set text [read $f]
	close $f
	return $text
}

proc ::mcp::start {} {
	variable dir
	variable chan
	file mkdir $dir
	# Another live xschem serving this directory would share the FIFO: each of the two would get some requests
	set ready [file join $dir ready]
	if {[file exists $ready]} {
		set other [string trim [::mcp::slurp $ready]]
		if {$other ne "" && $other != [pid] && ![catch {::mcp::slurp /proc/$other/comm} comm]
				&& [string trim $comm] eq [string trim [::mcp::slurp /proc/[pid]/comm]]} {
			puts stderr "EDA_MCP bridge: $dir is served by process $other; this one does not attach"
			return
		}
	}
	set fifo [file join $dir command]
	if {![file exists $fifo]} {
		exec mkfifo -m 600 $fifo
	}
	# Opened for reading and writing, so that a writer closing the FIFO never ends the input
	set chan [open $fifo {RDWR NONBLOCK}]
	fconfigure $chan -blocking 0 -buffering line -translation lf -encoding ascii
	fileevent $chan readable ::mcp::readable
	after idle ::mcp::baseline
	set f [open $ready w]
	puts $f [pid]
	close $f
}

proc ::mcp::baseline {} {
	variable base_frame [info frame]
}

proc ::mcp::readable {} {
	variable chan
	variable base_frame
	# One request at a time: a script that opens a modal dialog runs a nested event loop, which must not start the
	# next request
	fileevent $chan readable {}
	# Called from a nested event loop (a dialog of the user's, which holds an instance's index, or one of xschem's
	# waiting for an answer), a request would change the schematic under it: xschem could use a freed instance.
	# Requests wait until the dialog is closed. The main loop's depth is the least seen (the first idle callback
	# may have run inside an update)
	set depth [info frame]
	if {$depth < $base_frame} {
		set base_frame $depth
	}
	if {$depth > $base_frame} {
		after 200 [list fileevent $chan readable ::mcp::readable]
		return
	}
	# Whatever a request does, the handler is set again afterwards
	catch {::mcp::drain}
	fileevent $chan readable ::mcp::readable
}

proc ::mcp::drain {} {
	variable chan
	variable dir
	while {[gets $chan line] >= 0} {
		set id [string trim $line]
		if {![regexp {^[A-Za-z0-9_]+$} $id]} continue
		set request [file join $dir $id.req]
		if {[catch {
			set f [open $request r]
			fconfigure $f -encoding utf-8 -translation lf
			set script [read $f]
			close $f
			file delete $request
		} message]} {
			catch {::mcp::reply $id 1 "no request $request: $message" ""}
			continue
		}
		::mcp::run $id $script
	}
}

# Runs one script with puts to stdout and stderr captured
proc ::mcp::run {id script} {
	variable captured ""
	rename ::puts ::mcp::_puts
	proc ::puts args {
		set nonewline [expr {[lindex $args 0] eq "-nonewline"}]
		set rest [expr {$nonewline ? [lrange $args 1 end] : $args}]
		if {[llength $rest] == 1 || ([llength $rest] == 2 && [lindex $rest 0] in {stdout stderr})} {
			append ::mcp::captured [lindex $rest end] [expr {$nonewline ? "" : "\n"}]
		} else {
			::mcp::_puts {*}$args
		}
		# puts returns nothing, so a script that ends in puts does not repeat its output as the result
		return
	}
	set code [catch {uplevel #0 $script} result opts]
	# Also when the script removed or renamed puts
	catch {rename ::puts {}}
	catch {rename ::mcp::_puts ::puts}
	::mcp::reply $id $code $result [expr {$code == 1 ? [dict get $opts -errorinfo] : ""}]
}

proc ::mcp::reply {id code result trace} {
	variable dir
	variable captured
	set tmp [file join $dir $id.tmp]
	set f [open $tmp w]
	fconfigure $f -encoding utf-8 -translation lf
	puts -nonewline $f $captured
	if {$code == 1} {
		puts $f "RESULT: ERROR ($result)"
		puts $f $trace
	} else {
		puts $f "RESULT: $result"
	}
	close $f
	file rename -force $tmp [file join $dir $id.out]
}

::mcp::start

# EDA_MCP bridge for xschem: what server_side/virtuoso/MCP_setup.il is for Virtuoso.
# Loaded into a running xschem with: xschem --command {source mcp_bridge.tcl}
#
# The MCP server writes requests into the FIFO $dir/command, one per line: "<id> <base64 Tcl script>".
# This xschem evaluates each script at global level, with every xschem command at hand, and writes
# $dir/<id>.out: what the script printed to stdout, then "RESULT: <value>", or "RESULT: ERROR (<message>)"
# followed by the Tcl error trace. $dir is $env(MCP_BRIDGE_DIR), else /tmp/eda_mcp/xschem.

namespace eval ::mcp {
	variable dir [expr {[info exists ::env(MCP_BRIDGE_DIR)] ? $::env(MCP_BRIDGE_DIR) : "/tmp/eda_mcp/xschem"}]
	variable chan ""
	variable captured ""
}

proc ::mcp::start {} {
	variable dir
	variable chan
	file mkdir $dir
	set fifo [file join $dir command]
	if {![file exists $fifo]} {
		exec mkfifo -m 600 $fifo
	}
	# Opened for reading and writing, so that a writer closing the FIFO never ends the input
	set chan [open $fifo {RDWR NONBLOCK}]
	fconfigure $chan -blocking 0 -buffering line -translation lf -encoding ascii
	fileevent $chan readable ::mcp::readable
	set f [open [file join $dir ready] w]
	puts $f [pid]
	close $f
}

proc ::mcp::readable {} {
	variable chan
	# One request at a time: a script that opens a modal dialog runs a nested event loop, which must not
	# start the next request
	fileevent $chan readable {}
	while {[gets $chan line] >= 0} {
		set line [string trim $line]
		if {$line eq ""} continue
		lassign $line id payload
		if {![regexp {^[A-Za-z0-9_]+$} $id]} continue
		if {[catch {encoding convertfrom utf-8 [binary decode base64 $payload]} script]} {
			::mcp::reply $id 1 "request is not base64: $script" ""
			continue
		}
		::mcp::run $id $script
	}
	fileevent $chan readable ::mcp::readable
}

# Runs one script with puts to stdout captured
proc ::mcp::run {id script} {
	variable captured ""
	rename ::puts ::mcp::_puts
	proc ::puts args {
		set nonewline [expr {[lindex $args 0] eq "-nonewline"}]
		set rest [expr {$nonewline ? [lrange $args 1 end] : $args}]
		if {[llength $rest] == 1 || ([llength $rest] == 2 && [lindex $rest 0] eq "stdout")} {
			append ::mcp::captured [lindex $rest end] [expr {$nonewline ? "" : "\n"}]
		} else {
			::mcp::_puts {*}$args
		}
		# puts returns nothing, so a script that ends in puts does not repeat its output as the result
		return
	}
	set code [catch {uplevel #0 $script} result opts]
	rename ::puts {}
	rename ::mcp::_puts ::puts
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

# The session of one tool, run inside the container by container_shell.sh (docker exec -i ... bash -c "<this>").
#
# docker exec leaves the processes of an exec running when its client goes away, and an ngspice REPL (ngspice -p)
# never exits at the end of its input: it spins, its plot windows open. So the tool's shell runs in a session of its
# own, fed through a FIFO, and when the client's input ends (the server stopped or closed the session) everything in
# that session ends with it. When the shell exits by itself, the exec ends too, so that the client notices at once.
# xschem and KLayout run in sessions of their own (setsid) and stay.
dir=$(mktemp -d /tmp/eda_mcp_session.XXXXXX) || exit 1
mkfifo -m 600 "$dir/input"
# <&0: without it, a background command of a shell without job control reads /dev/null
cat <&0 > "$dir/input" &
relay=$!
# 2>&1: docker exec copies stdout and stderr apart, and their order between them is lost; an error message would
# arrive after the end of its command's output, and pass for the next command's
setsid bash < "$dir/input" 2>&1 &
shell=$!
wait -n
pkill -KILL -s "$shell"
kill "$relay" 2> /dev/null
rm -rf "$dir"

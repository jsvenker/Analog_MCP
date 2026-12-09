#!/bin/bash
# The persistent shell of the iic_osic profile (config/iic_osic): bash in the X11 container of IIC-OSIC-TOOLS that
# its start_x.sh makes, which gives xschem and KLayout the user's display. The container is started first when it
# is not running: docker start, or start_x.sh from $IIC_OSIC_TOOLS_DIR when it does not exist yet (its log goes to
# /tmp/eda_mcp_start_x.log). $IIC_OSIC_CONTAINER names another container.
name=${IIC_OSIC_CONTAINER:-iic-osic-tools_xserver_uid_$(id -u)}
# Right after WSL starts its distribution for the server, dockerd may still be coming up
for _ in $(seq 30); do docker info > /dev/null 2>&1 && break; sleep 1; done
case "$(docker inspect -f '{{.State.Status}}' "$name" 2>/dev/null)" in
	running) ;;
	"")
		if [ -z "${IIC_OSIC_TOOLS_DIR:-}" ]; then
			echo "EDA_MCP: container $name does not exist; set IIC_OSIC_TOOLS_DIR to an iic-osic-tools checkout to have its start_x.sh make it" >&2
			exit 1
		fi
		(cd "$IIC_OSIC_TOOLS_DIR" && ./start_x.sh) > /tmp/eda_mcp_start_x.log 2>&1 < /dev/null ;;
	*) docker start "$name" > /dev/null ;;
esac
# docker exec leaves the processes of an exec running when its client goes away, and an ngspice REPL (ngspice -p)
# never exits at the end of its input: it spins, its plot windows open. So the shell runs in a session of its own,
# fed through a FIFO, and when the client's input ends (the server stopped or closed this session) everything
# in that session ends with it. xschem and KLayout run in sessions of their own (setsid) and stay.
exec docker exec -i "$name" bash -c '
fifo=$(mktemp -u /tmp/eda_mcp_session.XXXXXX)
mkfifo -m 600 "$fifo"
setsid bash < "$fifo" &
session=$!
cat > "$fifo"
pkill -KILL -s "$session"
rm -f "$fifo"
'

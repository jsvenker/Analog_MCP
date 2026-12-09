#!/bin/bash
# The persistent shell of the iic_osic profile (config/iic_osic): bash in the X11 container of IIC-OSIC-TOOLS that
# its start_x.sh makes, which gives xschem and KLayout the user's display. The container is started first when it
# is not running: docker start, or start_x.sh from $IIC_OSIC_TOOLS_DIR when it does not exist yet (its log goes to
# /tmp/eda_mcp_start_x.log). $IIC_OSIC_CONTAINER names another container. The shell itself runs through
# session_relay.sh, beside this script. What goes wrong is said on stderr, which the server shows.
name=${IIC_OSIC_CONTAINER:-iic-osic-tools_xserver_uid_$(id -u)}
relay=$(cat "$(dirname "$(readlink -f "$0")")/session_relay.sh") || exit 1
status() { docker inspect -f '{{.State.Status}}' "$name" 2> /dev/null; }

# Right after WSL starts its distribution for the server, dockerd may still be coming up
for _ in $(seq 20); do docker info > /dev/null 2>&1 && break; sleep 1; done
if ! docker info > /dev/null 2>&1; then
	echo "EDA_MCP: Docker does not answer (docker info fails): start it, then try again" >&2
	exit 1
fi

# One shell at a time makes or starts the container: the tools of a server, and the servers of several sessions,
# may connect at once. A first start_x.sh may pull the image, which takes minutes (the profile's init_timeout)
exec 9> /tmp/eda_mcp_container.lock
if ! flock -w 540 9; then
	echo "EDA_MCP: another server has been starting $name for 9 minutes (lock /tmp/eda_mcp_container.lock)" >&2
	exit 1
fi
case "$(status)" in
	running) ;;
	paused) docker unpause "$name" > /dev/null || exit 1 ;;
	"")
		if [ -z "${IIC_OSIC_TOOLS_DIR:-}" ]; then
			echo "EDA_MCP: container $name does not exist; set IIC_OSIC_TOOLS_DIR to an iic-osic-tools checkout to have its start_x.sh make it" >&2
			exit 1
		fi
		# 9>&-: the lock is not start_x.sh's to keep (with Docker Desktop it stays running, its socat with it)
		if ! (cd "$IIC_OSIC_TOOLS_DIR" && ./start_x.sh) > /tmp/eda_mcp_start_x.log 2>&1 < /dev/null 9>&-; then
			echo "EDA_MCP: start_x.sh did not make $name:" >&2
			tail -n 20 /tmp/eda_mcp_start_x.log >&2
			exit 1
		fi ;;
	*) docker start "$name" > /dev/null || exit 1 ;;
esac
for _ in $(seq 40); do [ "$(status)" = running ] && break; sleep 0.25; done
if [ "$(status)" != running ]; then
	echo "EDA_MCP: container $name is $(status), not running" >&2
	exit 1
fi
# Not held for the life of the session
exec 9>&-

exec docker exec -i "$name" bash -c "$relay"

#!/bin/sh
# Called by the existing /etc/rc.local hook. Details and rollback live in the launcher.
exec sh /data/bridge-service.sh start >>/tmp/bridge-service.log 2>&1

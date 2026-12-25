#!/bin/sh
# Keys and settings outlive a removal. "apt purge" deletes them; RPM has no
# such step, so on Red Hat systems they stay until someone deletes them.
set -e

if [ -d /run/systemd/system ]; then
    systemctl daemon-reload || true
fi

if [ "$1" = purge ]; then
    rm -rf /var/lib/foundry-local-proxy
fi

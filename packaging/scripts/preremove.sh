#!/bin/sh
# Debian passes "remove" or "upgrade"; RPM passes how many versions remain.
set -e

case "$1" in
    remove | 0)
        if [ -d /run/systemd/system ]; then
            systemctl disable --now foundry-local-proxy.service || true
        fi
        ;;
esac

#!/bin/sh
# Runs after an installation and after an upgrade, on Debian and Red Hat systems.
set -e

systemd-sysusers foundry-local-proxy.conf
systemd-tmpfiles --create foundry-local-proxy.conf

# A container has no running systemd; "setup" starts nothing there either.
if [ -d /run/systemd/system ]; then
    systemctl daemon-reload
    # Only a service that is already running gets the new version. A new
    # installation has nothing to serve before "foundry-local-proxy setup".
    systemctl try-restart foundry-local-proxy.service || true
else
    echo "systemd is not running; start the proxy with 'foundry-local-proxy start'."
fi

if [ ! -e /var/lib/foundry-local-proxy/.secrets/foundry.json ]; then
    echo "Run 'sudo foundry-local-proxy setup' to configure the proxy."
fi

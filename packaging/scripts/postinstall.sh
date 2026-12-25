#!/bin/sh
# Runs after an installation and after an upgrade, for the deb and for the RPM.
set -e

systemd-sysusers mintweir.conf
systemd-tmpfiles --create mintweir.conf

# A container has no running systemd; "setup" starts nothing there either.
if [ -d /run/systemd/system ]; then
    systemctl daemon-reload
    # Only a service that is already running gets the new version. A new
    # installation has nothing to serve before "mintweir setup".
    systemctl try-restart mintweir.service || true
else
    echo "systemd is not running; start the proxy with 'mintweir start'."
fi

if [ ! -e /var/lib/mintweir/.secrets/foundry.json ]; then
    echo "Run 'sudo mintweir setup' to configure the proxy."
fi

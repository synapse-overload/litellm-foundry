#!/bin/sh
# The system-wide command. Its state is shared with the service, unless the
# caller chose another directory. "-I" keeps the caller's Python settings,
# packages and working directory out of the proxy.
: "${FOUNDRY_PROXY_STATE_DIR:=/var/lib/foundry-local-proxy}"
export FOUNDRY_PROXY_STATE_DIR

exec /usr/lib/foundry-local-proxy/bin/python3 -I -m foundry_local_proxy.cli "$@"

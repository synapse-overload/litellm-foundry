#!/bin/sh
# The system-wide command. Its state is shared with the service, unless the
# caller chose another directory. "-I" keeps the caller's Python settings,
# packages and working directory out of the proxy.
: "${MINTWEIR_STATE_DIR:=/var/lib/mintweir}"
export MINTWEIR_STATE_DIR

exec /usr/lib/mintweir/bin/python3 -I -m mintweir.cli "$@"

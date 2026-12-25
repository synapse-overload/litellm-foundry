#!/bin/sh
# Install the packages on this machine, use them, and remove them again.
#
# Run as root on a disposable system, such as a container. Give it the
# directory with the packages. It uses a made-up key and never contacts Azure.
set -eu

packages=$1
state=/var/lib/foundry-local-proxy
work=$(mktemp -d)
chmod 755 "$work"

say() { printf '\n== %s\n' "$*"; }
fail() { echo "FAILED: $*" >&2; exit 1; }
as() { user=$1; shift; runuser -u "$user" -- "$@"; }
refused() { if "$@" >"$work/refused" 2>&1; then fail "was allowed: $*"; fi; }
with_systemd() { [ -d /run/systemd/system ]; }

if command -v apt-get >/dev/null; then
    export DEBIAN_FRONTEND=noninteractive
    architecture=$(dpkg --print-architecture)
    install() { apt-get install -qq -y --reinstall "$packages"/*_"$architecture".deb >/dev/null; }
    remove() { apt-get remove -qq -y foundry-local-proxy >/dev/null; }
    apt-get update -qq
elif command -v zypper >/dev/null; then
    architecture=$(uname -m)
    install() {
        zypper --quiet --non-interactive install --force --allow-unsigned-rpm \
            "$packages"/*."$architecture".rpm >/dev/null
    }
    remove() { zypper --quiet --non-interactive remove foundry-local-proxy >/dev/null; }
else
    architecture=$(uname -m)
    install() {
        action=install
        ! rpm -q foundry-local-proxy >/dev/null || action=reinstall
        dnf -q -y "$action" "$packages"/*."$architecture".rpm >/dev/null
    }
    remove() { dnf -q -y remove foundry-local-proxy >/dev/null; }
    command -v runuser >/dev/null || dnf -q -y install util-linux >/dev/null
fi

wait_until_ready() {
    waited=0
    until foundry-local-proxy check >/dev/null 2>&1; do
        waited=$((waited + 1))
        if [ "$waited" -ge 90 ]; then
            foundry-local-proxy check >&2 || true
            [ ! -e "$work/log" ] || tail -n 50 "$work/log" >&2
            fail "the proxy did not become ready"
        fi
        sleep 1
    done
}

say "Install"
install
getent passwd foundry-local-proxy >/dev/null || fail "no service account"
getent group foundry-proxy-users >/dev/null || fail "no group for users"
if with_systemd && systemctl is-active foundry-local-proxy; then
    fail "the service runs before setup"
fi

say "Set up without questions"
echo made-up-key >"$work/key"
chmod 600 "$work/key"
cat >"$work/snapshot.json" <<JSON
{"schema": 3, "endpoint": "https://my-foundry.openai.azure.com/openai/v1",
 "account": "elsewhere", "synced_at": "$(date -u +%Y-%m-%dT%H:%M:%S+00:00)",
 "deployments": {"astra": {"name": "astra", "state": "Succeeded",
  "model": "gpt-6.2-astra", "format": "OpenAI", "responses": true,
  "limits": {"tpm": 1000}}}}
JSON
set_up() {
    foundry-local-proxy setup --endpoint https://my-foundry.openai.azure.com \
        --key-file "$work/key" --snapshot "$work/snapshot.json" --port 4100
}
set_up

if with_systemd; then
    systemctl is-active foundry-local-proxy
    systemctl is-enabled foundry-local-proxy
    [ "$(ps -o user= -p "$(systemctl show -P MainPID foundry-local-proxy)" | cut -c1-7)" = foundry ] ||
        fail "the service does not run under its own account"
else
    # With the account and groups of the unit. Without -g, the first group after
    # -G would replace the account's own, which may read the model key.
    runuser -u foundry-local-proxy -g foundry-local-proxy -G foundry-proxy-users -- \
        env HOME=/tmp foundry-local-proxy start >"$work/log" 2>&1 &
fi
wait_until_ready
foundry-local-proxy check

say "Access"
useradd -m member
useradd -m stranger
usermod -aG foundry-proxy-users member
echo '{}' >"$state/.secrets/azure-login.json"
chmod 600 "$state/.secrets/azure-login.json"

as member foundry-local-proxy check
as member foundry-local-proxy configure
as member grep -q astra /home/member/.copilot/providers.json
refused as member cat "$state/.secrets/foundry.json"
refused as member cat "$state/.secrets/azure-login.json"
refused as member foundry-local-proxy setup --endpoint x
grep -q sudo "$work/refused" || fail "no hint about sudo"

refused as stranger foundry-local-proxy check
grep -q foundry-proxy-users "$work/refused" || fail "no hint about the group"
refused as stranger cat "$state/.secrets/proxy.key"
refused as stranger ls "$state/.secrets"

as foundry-local-proxy cat "$state/.secrets/foundry.json" >/dev/null
refused as foundry-local-proxy cat "$state/.secrets/azure-login.json"
refused as foundry-local-proxy touch "$state/.secrets/new"
refused as foundry-local-proxy touch "$state/.local/new"
refused as foundry-local-proxy touch /usr/lib/foundry-local-proxy/new

say "Install again, as an upgrade does"
key=$(cksum <"$state/.secrets/proxy.key")
install
[ "$key" = "$(cksum <"$state/.secrets/proxy.key")" ] || fail "the local key changed"
if with_systemd; then
    systemctl is-active foundry-local-proxy || fail "the upgrade stopped the service"
    wait_until_ready
    as member foundry-local-proxy check
fi

say "Remove"
remove
if with_systemd && systemctl is-active foundry-local-proxy; then
    fail "the service outlived its package"
fi
[ ! -e /usr/bin/foundry-local-proxy ] || fail "the command was left behind"
[ -e "$state/.secrets/foundry.json" ] || fail "removal deleted the settings"

if command -v apt-get >/dev/null; then
    apt-get purge -qq -y foundry-local-proxy >/dev/null
    [ ! -e "$state" ] || fail "purge kept the keys"
fi

say "Everything passed"

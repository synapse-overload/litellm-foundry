# Developing the proxy

This is for changing the code. To use the proxy, read the [README](README.md); to start it from a
checkout, [docs/run-from-source.md](docs/run-from-source.md).

## Where things are documented

| Document | Contents |
| --- | --- |
| [AGENTS.md](AGENTS.md) | module layout, commit format, code conventions and what must never be committed, for people and coding agents alike |
| [docs/litellm-primer.md](docs/litellm-primer.md) | the LiteLLM concepts used here, and how the proxy uses or overrides each; start here |
| [docs/admission-control.md](docs/admission-control.md) | why admission control works the way it does, and the evidence for it |
| [docs/litellm-contract.md](docs/litellm-contract.md) | what the proxy assumes about the pinned LiteLLM, and the checks before upgrading it |
| [.agents/skills/README.md](.agents/skills/README.md) | the skills and the reviewer role shared by the coding agents |
| [SECURITY.md](SECURITY.md) | how to report a vulnerability privately |

The README and [docs/rate-limiting.md](docs/rate-limiting.md) are for users. Update them in the
same change that alters what a user sees or types; put reasons, evidence and internals in the
documents above.

## The system-wide installation

The deb and RPM packages install the files in `packaging/systemd`. They run the proxy as a
system service, from `/var/lib/mintweir`, under its own account.

| File in the state directory | Who can read it, besides root |
| --- | --- |
| `.secrets/foundry.json`, the Azure key | the service |
| `.secrets/proxy.key`, the port and endpoint, the deployment snapshot | the service and members of `mintweir-users` |
| `.secrets/azure-login.json`, the Azure sign-in, and everything else | nobody |

- **Root owns the configuration.** The service can write only its telemetry, so a fault in the
  proxy cannot change its own settings or reach the Azure sign-in. Only root runs `setup`.
- **`private_files.atomic_write` sets the access** before a file appears, using the list in
  `system_state.py`. A new shared file must be added there; anything else stays private to root.
- **The service never changes the firewall.** That needs the Azure sign-in, which it cannot read.
- **`Type=notify`:** the proxy tells systemd when its port accepts connections. LiteLLM can take
  over half a minute to load on a small computer.
- **Containers** without systemd run the same `setup`, then `mintweir start` in the
  foreground.

`systemd-analyze security --offline=true packaging/systemd/mintweir.service` rates the
unit's sandbox.

## The packages

`packaging/build.py` builds a deb and an RPM of each package, for the architecture it runs on. It
needs [nfpm](https://nfpm.goreleaser.com) and writes to `dist`:

```sh
uv run packaging/build.py --nfpm PATH_TO_NFPM
```

| Package | Contents | Changes |
| --- | --- | --- |
| `mintweir-runtime`, about 200 MB | Python and the locked dependencies, in `/usr/lib/mintweir` | when `uv.lock` or the build script changes |
| `mintweir`, under 1 MB | the proxy, its command and its service | with every release |

- **The proxy requires the exact runtime it was built with**, because it relies on internals of one
  LiteLLM version. The runtime's version is LiteLLM's, followed by the time of its last change.
- **Modules are compiled during the build**, because the service cannot write next to them.
- **`litellm-enterprise` is never included.** Its license forbids distributing it. `pyproject.toml`
  excludes it, and the build fails if it appears.
- **Supported:** Debian 13, Ubuntu 24.04 and 26.04, Fedora 45 and openSUSE Leap 16.1, on x86-64 and
  arm64.

The `Packages` workflow only builds them. Before a release, or after a change in `packaging`, test
the installation in containers, using the packages in `dist`:

```sh
for image in debian:13 ubuntu:24.04 ubuntu:26.04 fedora:45 opensuse/leap:16.1; do
    podman run --rm --volume "$PWD:/src:ro" "docker.io/$image" \
        /src/packaging/test-install.sh /src/dist || echo "$image failed"
done
```

Those containers have no systemd. To test the service too, start it in one, wait until it is up, and
run the script there. systemd needs `SYS_ADMIN` to switch to the service's account:

```sh
podman run --detach --name mintweir-test --systemd=always --cap-add SYS_ADMIN \
    --volume "$PWD:/src:ro" docker.io/debian:13 \
    sh -c 'apt-get update && apt-get install -y systemd dbus procps; exec /usr/lib/systemd/systemd'
until podman exec mintweir-test test -d /run/systemd/system; do sleep 1; done
podman exec mintweir-test /src/packaging/test-install.sh /src/dist
podman rm --force mintweir-test
```

Run `packaging/test-install.sh` only on a system you can throw away: it adds users and removes the
proxy's state.

### Release

1. Raise `version` in `pyproject.toml`, run `uv lock`, and merge that.
2. Tag the merge commit `vVERSION` and push the tag. The `Packages` workflow builds everything again
   and attaches it, with checksums, to a **draft** release. A `v` tag cannot be moved or deleted.
3. Test the draft's packages: if the same code passed the tests above, one deb and one RPM system are
   enough. Then publish the release on GitHub.

The release's files have no version in their names, because the README links to them through
`releases/latest/download/`. Do not rename them.

## Source control and local checks

Commit the Bicep template, Python package, LiteLLM configuration, and `uv.lock`.
Credentials, virtual environments, session histories, and quota exports stay local.

After changing `main.bicep` or `foundry-models.json`, also rebuild the template that the package
ships, with the [Bicep](https://github.com/Azure/bicep/releases) version pinned in
[`ci.yml`](.github/workflows/ci.yml), which compares the two:

```sh
cd mintweir/data && bicep build main.bicep --stdout > main.json
```

```text
uv run pytest --cov
uv run ruff check
uv run ruff format --diff
uv run mypy --platform linux
uv run mypy --platform win32
```

- **[Coverage](https://coverage.readthedocs.io/):** `pytest --cov` runs the whole suite with
  branch coverage, child processes included, and fails below the `fail_under` floor in
  `pyproject.toml`. Python reports a broken call only when that line runs, so a dependency
  upgrade can break an untested path unnoticed. Raise the floor as tests are added. After a full
  run, `uv run coverage html` writes a line-by-line report to `htmlcov/index.html`; CI shows the
  table on the test job's summary page and keeps the report as the `coverage-html` artifact.
- **One module:** `uv run pytest tests/test_proxy.py`, without coverage.
- **[Ruff](https://docs.astral.sh/ruff/):** the two commands above change nothing.
  `uv run ruff check --fix` applies the safe fixes, and `uv run ruff format` reformats.
- **[mypy](https://mypy.readthedocs.io/)** runs once for Linux and once for Windows.

All are configured in [`pyproject.toml`](pyproject.toml), for the project's Python 3.15.

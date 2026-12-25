# Developing the proxy

This is for changing the code. To use the proxy, read the [README](README.md).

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

The deb and RPM packages will install the files in `packaging/systemd`. They run the proxy as a
system service, from `/var/lib/foundry-local-proxy`, under its own account.

| File in the state directory | Who can read it, besides root |
| --- | --- |
| `.secrets/foundry.json`, the Azure key | the service |
| `.secrets/proxy.key`, the port and endpoint, the deployment snapshot | the service and members of `foundry-proxy-users` |
| `.secrets/azure-login.json`, the Azure sign-in, and everything else | nobody |

- **Root owns the configuration.** The service can write only its telemetry, so a fault in the
  proxy cannot change its own settings or reach the Azure sign-in. Only root runs `setup`.
- **`private_files.atomic_write` sets the access** before a file appears, using the list in
  `system_state.py`. A new shared file must be added there; anything else stays private to root.
- **The service never changes the firewall.** That needs the Azure sign-in, which it cannot read.
- **`Type=notify`:** the proxy tells systemd when its port accepts connections. LiteLLM can take
  over half a minute to load on a small computer.
- **Containers** without systemd run the same `setup`, then `foundry-local-proxy start` in the
  foreground.

`systemd-analyze security --offline=true packaging/systemd/foundry-local-proxy.service` rates the
unit's sandbox.

## Source control and local checks

Commit the Bicep template, Python package, LiteLLM configuration, and `uv.lock`.
Credentials, virtual environments, session histories, and quota exports stay local.

After changing `main.bicep` or `foundry-models.json`, also rebuild the template that the package
ships, with the [Bicep](https://github.com/Azure/bicep/releases) version pinned in
[`ci.yml`](.github/workflows/ci.yml), which compares the two:

```sh
cd foundry_local_proxy/data && bicep build main.bicep --stdout > main.json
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

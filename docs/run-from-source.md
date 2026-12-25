# Run from the source code

For Windows, macOS, and Linux systems without a [package](../README.md#install), and to try a
change to the code. Everything else in the [README](../README.md) applies here too.

Install [uv](https://docs.astral.sh/uv/) (0.13.15 or newer), clone this repository and work from
its root. Use separate checkouts on Windows and Linux/WSL: a `.venv` is not portable between
operating systems.

```text
uv sync --locked
uv run foundry-local-proxy setup
uv run foundry-local-proxy configure
uv run foundry-local-proxy start
```

What differs from an installed package:

- **Commands:** put `uv run` in front, and leave out `sudo`. The older names `foundry`, for managing
  Azure, and `proxy`, for running the proxy, work too.
- **No service:** `start` runs the proxy in the foreground; stop it with Ctrl+C. Where the README
  says to restart the service, stop it and run `start` again.
- **State:** keys are in `.secrets` in the checkout; snapshots, firewall journals and telemetry are
  in `.local`. Keep the checkout somewhere only trusted users can write. If you move it, remove the
  old `litellm` provider entries and rerun `configure`, so that the path of the key is correct.
- **Settings:** edit `foundry_local_proxy/data/litellm.policy.yaml` and `foundry-models.json`
  in the checkout.

## Start Copilot with a temporary proxy

```sh
uv run foundry-local-proxy launch
```

`launch` uses a separate Copilot home, `.copilot-local` (or `--home PATH`), which may prompt for
GitHub sign-in, and a temporary provider file, proxy key and port. It checks the model list without
inference before starting Copilot. When Copilot exits, it stops only its own proxy and removes its
temporary files. On Windows it supports native Copilot CLI and standard npm installations. Pass
Copilot options after `--`: `uv run foundry-local-proxy launch -- --model litellm/astra`.

It discards its proxy's output, so there is no log. `status` works from another terminal while
Copilot is running. It needs the port that `launch` prints as `LiteLLM ready at 127.0.0.1:PORT`,
and the session's temporary key, in the `foundry-session-ID` directory of its home:

```text
uv run foundry-local-proxy status --port PORT --existing-proxy-key .copilot-local/foundry-session-ID/proxy.key
```

## Deploy with Azure CLI instead

The equivalent of `foundry-local-proxy deploy`, with Azure CLI and Bicep installed:

```sh
az group create --subscription SUB --name RG --location francecentral
az deployment group create --subscription SUB --resource-group RG --mode Incremental --template-file foundry_local_proxy/data/main.bicep --parameters foundryName=ACCOUNT allowedPublicIp=IP location=francecentral
```

Set `modelCapacity=N`, or the per-alias `modelCapacities` object in a parameters file, to include
models.

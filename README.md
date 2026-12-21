This repo was heavily AI coded using Fireworks Nexus and GPT 6.3 Astra, and contains my submission for the Fireworks Nexus Buildathon.

<img width="1254" height="1254" alt="image" src="https://github.com/user-attachments/assets/a398d379-7965-4225-9772-54dbc476ad5b" />

# Tuco Mini

Run a simulated TurboPi robot or connect Codex to a compatible robot over MCP.

## Run the simulator

On macOS or Linux, install [uv](https://docs.astral.sh/uv/) and use Python 3.12 or newer. From the repository root, run

```sh
uv sync --locked
uv run tuco wake --sim
```

Leave that terminal open. In a second terminal in the same directory, check the status and open the synthetic camera feed.

```sh
uv run tuco status
uv run tuco watch
```

Press **Ctrl+C** in the viewer terminal to close the feed, then in the simulator terminal to shut down.

## Connect Codex

With the simulator running, copy [codex.example.toml](codex.example.toml) into `.codex/config.toml`. If the file already exists, merge the `mini` section. Replace both paths with the absolute path to this checkout.

Open a fresh project chat and ask Codex to call `mini.observe()`. You should see a synthetic image and `hardware="sim"`.

## Run on hardware

Follow the [hardware setup and safety checks](HARDWARE.md) first. A compatible Pi installation is required. Start with motion disabled and keep the physical cutoff accessible.

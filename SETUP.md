# Setup

This source snapshot does not include an installable build. Use a fresh world or a separate test save for in-game checks.

## Prerequisites

- Windows with **Satisfactory 1.2** (Steam).
- **Satisfactory Mod Loader (SML) 3.12.1** and its starter project, to build the C++ mod.
- The custom **Unreal Engine 5.6.1-CSS** editor, **Visual Studio 2022**, and **Wwise 2025.1.6.9117**, as required by the SML starter project.
- **Python 3.12** for the agent and tests.
- **Git**.

You can run the Python tests without Satisfactory or the mod toolchain.

## 1. Get the code

```powershell
git clone https://github.com/Shigotaku/Pioneer-Autopilot-Beta.git
cd Pioneer-Autopilot-Beta
```

## 2. Python environment and offline tests

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\python -m pytest
```

The tests run against a mock of the mod API, so the game does not need to be running.

To try the API without the game, start the mock server:

```powershell
.\.venv\Scripts\python -m agent.mock_server --port 8090
```

## 3. Build and install the mod

1. Put the plugin where Alpakit looks for mods, for example by setting $SmlRoot to your SML project directory and running this from the repo root:
   ```powershell
   New-Item -ItemType Junction -Path (Join-Path $SmlRoot "Mods\PioneerAutopilot") -Target (Join-Path $PWD "mod\PioneerAutopilot")
   ```
2. Regenerate Visual Studio project files for `FactoryGame.uproject`.
3. Build the editor target, or package with Alpakit.
4. Launch the game and load a save. The mod listens on `127.0.0.1:8090`.

## 4. Start the agent

```powershell
.\.venv\Scripts\python -m agent.planner
```

Send a command from the terminal instead of in-game chat:

```powershell
.\.venv\Scripts\python -m agent.planner --command "mine 10 iron"
```

Or use the agent CLI, which prints one JSON object per call:

```powershell
.\.venv\Scripts\python -m agent.cli status
.\.venv\Scripts\python -m agent.cli cmd "mine 20 iron"
.\.venv\Scripts\python -m agent.cli pause
.\.venv\Scripts\python -m agent.cli resume
.\.venv\Scripts\python -m agent.cli stop
.\.venv\Scripts\python -m agent.cli state --peek
```

In game, type `/ai <command>` in chat, for example `/ai mine 20 iron`, `/ai pause`, or `/ai status`.

## Optional LLM configuration

Set environment variables; never commit keys or `.env` files.

| Variable | Meaning |
| --- | --- |
| `PIONEER_LLM_PROVIDER` | `xai`, `openai`, `anthropic`, `ollama`, or `none` |
| `PIONEER_LLM_MODEL` | Model name for the chosen provider |
| `XAI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` | Provider API key |
| `OLLAMA_HOST` | Local Ollama address |

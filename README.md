# gg-core

![python](https://img.shields.io/badge/python-3.10%2B-blue)
![tests](https://img.shields.io/badge/tests-500%20passing-success)
![license](https://img.shields.io/badge/license-MIT-green)

**One CLI to run a fleet of AI coding agents in tmux — start, steer, observe, and resume
sessions for jcode, omp, kimi, dsh, and more, from scripts or from your phone.**

GitGantt session-management core: a thin, tested wrapper around libtmux that treats each
AI agent session as a managed unit with state detection (WORKING/IDLE), clean output
extraction, deduplication, and per-project agent memory. Pair it with
[gg-channels](https://github.com/kiran-plasma-ai/gg-channels) to drive sessions from
Telegram or voice.

## Install

```bash
uv sync
```

## CLI Usage

```bash
# Start a session
gg start myproject kimi

# Start with specific model
gg start myproject kimi -m minimax-m27-highspeed
gg start myproject coder -m grok-2
gg start myproject opencode -m gpt-4

# Connect (start + attach)
gg connect myproject

# jcode: resumes the project's newest jcode session automatically
gg connect myproject jcode
# ...and after `gg stop`, this remembers jcode and resumes the same project:
gg connect myproject

# Send a command
gg send myproject "fix the bug"

# View logs
gg logs myproject

# List sessions
gg ps

# Stop session
gg stop myproject
```

**Supported agents:** `jcode` (default), `omp`, `dsh`, `kimi`, `coder`, `grok`, `minimax`, `gemini`, `opencode`

`gg start` / `gg connect` use the project's last-used agent when the agent
argument is omitted, so a project started with `dsh` keeps resuming dsh after
a `gg stop`. An explicit agent still overrides it.

## Library Usage

```python
import gg_core

# Start a session (with optional model)
gg_core.start_session("myproject", "kimi")
gg_core.start_session("myproject", "kimi", model="minimax-m27-highspeed")

# Send a command
gg_core.send_command("myproject", "ls -la")

# List sessions
print(gg_core.list_sessions())

# Check if agent is working
if gg_core.is_working("myproject"):
    print("Agent is processing...")

# Stop session
gg_core.stop_session("myproject")
```

### Extraction & Cleaning

Extract and clean agent output from tmux pane captures:

```python
from gg_core.core.extraction import extract_since_last_input, detect_state_from_lines
from gg_core.core.dedup import get_dedup

# Capture tmux output (via libtmux or gg_core.core.tmux)
lines = [...]  # tmux pane lines

# Detect agent state (WORKING / IDLE)
state = detect_state_from_lines(lines)

# Extract agent output after last user message
output = extract_since_last_input(lines, agent="kimi")

# Deduplicate across poll cycles
dedup = get_dedup()
new_lines = dedup.get_new_lines("myproject", output)
```

The extraction pipeline includes:
- **Agent-aware cleaning**: Removes spinners, status bars, ANSI escapes
- **Typing-region filter**: Prevents user typing text from leaking into output
- **Styled line filtering**: Removes grey/italic internal agent notes (`Thinking...`, etc.)
- **State detection**: Detects WORKING/IDLE via unicode braille spinners and tool calls

## License

[MIT](LICENSE)

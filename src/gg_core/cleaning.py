from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum, auto
from functools import cache

from ._config import ANSI_ESCAPE

SPINNER_CHARS = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣷⣯⣟⡿⢿⣻⣽⣾🌑🌒🌓🌔🌕🌖🌗🌘"
_SPINNER_UNION = SPINNER_CHARS + "■⬝⬥◆⬩⬪"
TOOL_INDICATORS = ("Used Shell", "Used WriteFile", "Using Shell", "Tool:", "Running", "Executing")
_INPUT_HEADER_RE = re.compile(r"^\s*[─╌\-]{2,}\s*input\b")


class LineType(Enum):
    EMPTY = auto()
    SEPARATOR = auto()
    PROMPT_MARKER = auto()
    INPUT_MARKER = auto()
    TOOL_CALL = auto()
    STATUS_BAR = auto()
    BULLET = auto()
    CONTINUATION = auto()
    CONTENT = auto()


@dataclass(frozen=True)
class CleanedLine:
    original: str
    cleaned: str
    line_type: LineType
    agent: str = "generic"

    @property
    def is_visible(self) -> bool:
        return self.line_type in {
            LineType.EMPTY, LineType.CONTENT, LineType.BULLET,
            LineType.PROMPT_MARKER, LineType.INPUT_MARKER,
            LineType.TOOL_CALL, LineType.CONTINUATION,
        }


class AgentHandler:
    SPINNER_CHARS: str = ""
    PROMPT_MARKERS: tuple[str, ...] = ()
    STATUS_PATTERNS: tuple[re.Pattern[str], ...] = ()
    ACTIVITY_PATTERNS: tuple[re.Pattern[str], ...] = ()
    _spinner_table: dict[int, int | None] | None = None

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        cls._spinner_table = {ord(c): None for c in cls.SPINNER_CHARS} if cls.SPINNER_CHARS else None

    def is_typing_line(self, ansi_stripped: str) -> bool:
        stripped = ansi_stripped.lstrip()
        if "✨" in ansi_stripped:
            return False
        return any(stripped.startswith(m) for m in self.PROMPT_MARKERS)

    def _strip_spinners(self, line: str) -> str:
        return line.translate(self._spinner_table) if self._spinner_table is not None else line

    def filter_line(self, line: str, line_type: LineType) -> tuple[str, LineType]:
        line = self._strip_spinners(line)
        if not line.strip():
            return line, LineType.EMPTY
        for pattern in self.STATUS_PATTERNS:
            if pattern.match(line):
                return "", LineType.STATUS_BAR
        if self._check_activity(line):
            return "", LineType.EMPTY
        return line, line_type

    def _check_activity(self, line: str) -> bool:
        s = line.strip()
        for prefix in ("•", "·", "▸", "►", "▶", "-", "*"):
            if s.startswith(prefix):
                s = s[len(prefix):].lstrip()
        if s.lower().startswith("tool:"):
            after = s[5:].strip()
            if after and any(p.match(after) for p in self.ACTIVITY_PATTERNS):
                return True
        return any(p.match(s) for p in self.ACTIVITY_PATTERNS)


class KimiHandler(AgentHandler):
    SPINNER_CHARS = SPINNER_CHARS
    PROMPT_MARKERS: tuple[str, ...] = ("💫", "$ ")
    STATUS_PATTERNS: tuple[re.Pattern[str], ...] = (
        re.compile(r"^yolo\s+.*", re.IGNORECASE),
        re.compile(r"^plan\s+.*", re.IGNORECASE),
        re.compile(r".*ctrl-[a-z]:.*", re.IGNORECASE),
        re.compile(r".*shift-tab:.*", re.IGNORECASE),
        re.compile(r".*context:\s*\d+\.\d+%.*", re.IGNORECASE),
        re.compile(r"^⚙\s+bash:\s*\d+.*", re.IGNORECASE),
    )
    ACTIVITY_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
        re.compile(rf"^{v}\.{{3,}}", re.IGNORECASE)
        for v in (
            "Thinking", "Working", "Processing", "Composing", "Reading", "Parsing",
            "Analyzing", "Searching", "Writing", "Executing", "Applying",
            "Installing", "Updating", "Deleting", "Moving", "Copying",
        )
    ) + (re.compile(r"^Side\s+question:.*", re.IGNORECASE),)
    TOOL_OUTPUT_PATTERNS: tuple[re.Pattern[str], ...] = (
        re.compile(r"^exit code:\s*\d+.*", re.IGNORECASE),
        re.compile(r"^total \d+\s*$"),
        re.compile(r"^[drwxlst-]{10}\s+\d"),
        re.compile(r"^---\s+\S*/\S*"),
        re.compile(r"^\+\+\+\s+\S*/\S*"),
        re.compile(r"^@@ -\d+,?\d* \+\d+,?\d* @@"),
        re.compile(r"^stdout:\s*$", re.IGNORECASE),
        re.compile(r"^stderr:\s*$", re.IGNORECASE),
        re.compile(r"^output:\s*$", re.IGNORECASE),
        re.compile(r"^subagent\s+\w+\s*\(.*\)", re.IGNORECASE),
        re.compile(r"^\d+\s+more\s+tool\s+calls?\s*\.\.\.", re.IGNORECASE),
    )
    TOOL_VERBS: frozenset[str] = frozenset((
        "used", "running", "executing", "applying", "creating", "writing", "reading",
        "searching", "finding", "installing", "updating", "deleting", "moving", "copying",
    ))
    _MIN_TOOL_CALL_WORDS = 2
    _IN_PROGRESS_RE = re.compile(r"(Using|Running|Executing)\s+\w+\s*\([^)]*[/._-][^)]*\)")

    def _apply_early_filters(self, line: str, stripped: str, raw_stripped: str, line_type: LineType) -> tuple[str, LineType] | None:
        if raw_stripped.startswith("💫") and "✨" not in line and raw_stripped != "💫":
            return "", LineType.EMPTY
        for pattern in self.STATUS_PATTERNS:
            if pattern.match(line):
                return "", LineType.STATUS_BAR
        for pattern in self.TOOL_OUTPUT_PATTERNS:
            if pattern.match(line):
                return "", LineType.STATUS_BAR
        if self._IN_PROGRESS_RE.match(stripped):
            return "", LineType.EMPTY
        return None

    def _apply_transforms(self, line: str, line_type: LineType) -> tuple[str, LineType]:
        if "✨" in line:
            line = line.replace("✨", "User:")
            line_type = LineType.INPUT_MARKER
        if line_type == LineType.BULLET:
            words = line.lower().split()
            if len(words) >= self._MIN_TOOL_CALL_WORDS and words[1] in self.TOOL_VERBS:
                line = "Tool: " + line[1:].lstrip()
                line_type = LineType.TOOL_CALL
        if line_type == LineType.CONTINUATION:
            sl = line.lstrip().lower()
            if any(sl.startswith(v + " ") for v in ("used", "running", "executing")):
                line = "Tool: " + line.lstrip()
                line_type = LineType.TOOL_CALL
        return line, line_type

    def filter_line(self, line: str, line_type: LineType) -> tuple[str, LineType]:
        raw_stripped = line.strip()
        line = self._strip_spinners(line)
        stripped = line.strip()
        result = self._apply_early_filters(line, stripped, raw_stripped, line_type)
        if result is not None:
            return result
        line, line_type = self._apply_transforms(line, line_type)
        if self._check_activity(line):
            return "", LineType.EMPTY
        return line, line_type


class CoderHandler(AgentHandler):
    SPINNER_CHARS = "⠋⠙⠹⠸⠼⠴⠦⠧⠇"
    PROMPT_MARKERS = ("coder>", "...>")


class GrokHandler(AgentHandler):
    SPINNER_CHARS = "⠋⠙⠹⠸⠼⠴⠦⠧⠇"
    PROMPT_MARKERS = ()


class GeminiHandler(AgentHandler):
    SPINNER_CHARS = ""
    PROMPT_MARKERS = ("gemini>",)


class OpenCodeHandler(KimiHandler):
    PROMPT_MARKERS = ()
    STATUS_PATTERNS = (
        re.compile(r".*esc\s+interrupt.*tab\s+agents.*ctrl\+p\s+commands.*"),
        re.compile(r"^\s*(esc|ctrl\+[\w+]+)\s+\w+\s*$"),
        re.compile(r"^\s*\w+\s+agents\s*$"),
    )
    _TOOL_ICONS = ("$", "✱", "▣")

    def _convert_tool_icon(self, line: str, line_type: LineType) -> tuple[str, LineType]:
        stripped = line.strip()
        if line_type not in (LineType.CONTENT, LineType.CONTINUATION):
            return line, line_type
        for icon in self._TOOL_ICONS:
            if stripped.startswith(icon):
                return "Tool: " + stripped[len(icon):].strip(), LineType.TOOL_CALL
        return line, line_type

    def filter_line(self, line: str, line_type: LineType) -> tuple[str, LineType]:
        stripped = line.strip()
        if stripped.startswith("┃"):
            after = stripped[1:].strip()
            if after and after[0] in self._TOOL_ICONS:
                line, line_type = after, LineType.CONTENT
            else:
                return "", LineType.SEPARATOR
        line, line_type = super().filter_line(line, line_type)
        return self._convert_tool_icon(line, line_type)


class OmpHandler(KimiHandler):
    PROMPT_MARKERS = ()
    STATUS_PATTERNS = (
        re.compile(r".*\$\d+\.\d{2}\s*↓"),
        re.compile(r"\s*╰─"),
        re.compile(r".*⇧⇥ to change thinking effort"),
        re.compile(r"\s*Tip:\s"),
        re.compile(r"\s*[█▒▓▀▄▐▌]+"),
        re.compile(r"\s*[╭├╰]─.*[╮┤╯]\s*$"),
    )
    ACTIVITY_PATTERNS = (
        re.compile(r"⎋\s"),
        re.compile(r"(?:📁|⚙|✱|▣|🔧|🔍|🧠|🌐)\s+\S+:\s"),
    )
    TOOL_OUTPUT_PATTERNS = (re.compile(r"^⟦Wall:.*⟧$"),) + KimiHandler.TOOL_OUTPUT_PATTERNS
    _BOX_PREFIX_RE = re.compile(r"^\s*│\s?")
    _BOX_TOOL_RE = re.compile(r"^\s*│\s*([$✱▣])\s+(.*)$")
    _BOX_TRAILING_RE = re.compile(r"\s*│\s*$")

    def _unwrap_tool_box(self, line: str, line_type: LineType) -> tuple[str, LineType]:
        m = self._BOX_TOOL_RE.match(line)
        if m:
            body = self._BOX_TRAILING_RE.sub("", m.group(2))
            return f"Tool: {m.group(1)} {body.strip()}", LineType.TOOL_CALL
        prefix = self._BOX_PREFIX_RE.match(line)
        if prefix:
            body = self._BOX_TRAILING_RE.sub("", line[prefix.end():])
            return body, LineType.CONTENT
        return line, line_type

    def _apply_transforms(self, line: str, line_type: LineType) -> tuple[str, LineType]:
        return line, line_type

    def filter_line(self, line: str, line_type: LineType) -> tuple[str, LineType]:
        line, line_type = self._unwrap_tool_box(line, line_type)
        return super().filter_line(line, line_type)


class JcodeHandler(AgentHandler):
    SPINNER_CHARS = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
    PROMPT_MARKERS = ()
    STATUS_PATTERNS = (
        re.compile(r"^\s*(?:server|client):\s.*·\s*v?\d+\.\d+"),
        re.compile(r"^\s*/model to switch\b.*"),
        re.compile(r"^\s*Account router\b.*"),
        re.compile(r"^\s*No auto-routing accounts\b.*"),
        re.compile(r"^\s*skills:\s*\d+\s+loaded\s*$"),
        re.compile(r"^\s*✓\s*Switched to model:.*"),
        re.compile(r"^\s*Welcome to jcode onboarding\s*$"),
        re.compile(r"^\s*Use your keyboard to navigate\.\s*$"),
        re.compile(r"^\s*(?:Log in to get started|Connecting to server)\.*"),
        re.compile(r"^\s*\S+\s+\d+(?:\.\d+)?k?/\d+(?:\.\d+)?k\s+[▰▱]+.*% used\b.*"),
        re.compile(r"^\s*(?:\d+h\s*)?(?:\d+m\s*)?\d+(?:\.\d+)?s\s*·\s*[\d.]+\s*tps\s*·\s*↑.*$"),
        re.compile(r"^\s*[│╵┃]\s*$"),
    )
    ACTIVITY_PATTERNS = (
        re.compile(r"^(?:sending context|waiting for response|thinking|streaming|connecting)\b.*·\s*↑\d+"),
        re.compile(r"^\d+s\s*·\s*↑\d+\s*↓\d+"),
    )
    _GUTTER_RE = re.compile(r"\s*[│┃]\s*$")
    _USER_LINE_RE = re.compile(r"^\s*(\d+)›\s+(.*)$")
    _LIVE_PROMPT_RE = re.compile(r"^\s*\d+>\s*(?P<rest>.*?)\s*$")
    _ICON_RE = re.compile(r"[\ue000-\uf8ff\U000f0000-\U000ffffd]")

    def is_typing_line(self, ansi_stripped: str) -> bool:
        m = self._LIVE_PROMPT_RE.match(ansi_stripped)
        if not m:
            return False
        return bool(self._ICON_RE.sub("", m.group("rest")).strip())

    def filter_line(self, line: str, line_type: LineType) -> tuple[str, LineType]:
        line = self._GUTTER_RE.sub("", line)
        if self._LIVE_PROMPT_RE.match(line):
            return ("", LineType.INPUT_MARKER) if self.is_typing_line(line) else ("", LineType.STATUS_BAR)
        m = self._USER_LINE_RE.match(line)
        if m:
            return f"User: {m.group(2).strip()}", LineType.INPUT_MARKER
        return super().filter_line(line, line_type)


class GenericHandler(AgentHandler):
    pass


_HANDLERS: dict[str, type[AgentHandler]] = {
    "omp": OmpHandler, "kimi": KimiHandler, "coder": CoderHandler, "grok": GrokHandler,
    "minimax": CoderHandler, "gemini": GeminiHandler, "opencode": OpenCodeHandler,
    "jcode": JcodeHandler, "custom": GenericHandler,
}


@cache
def get_handler(agent: str) -> AgentHandler:
    return _HANDLERS.get(agent, GenericHandler)()


@cache
def _get_cleaner(agent: str) -> TmuxCleaner:
    return TmuxCleaner(agent)


class _FilterState:
    __slots__ = ("active", "from_typing")

    def __init__(self) -> None:
        self.active = False
        self.from_typing = False


class TmuxCleaner:
    _SEPARATOR_CHARS = frozenset("─━═┃│┊┤├┬┴┌┐└┘║╭╮╯╰╱╲╳")
    _BULLET_CHARS = frozenset("•·▪")
    _SEPARATOR_RATIO = 0.5

    def __init__(self, agent: str = "generic"):
        self.agent = agent
        self._handler = get_handler(agent)

    def clean_line(self, raw_line: str) -> CleanedLine:
        original = raw_line.rstrip("\n\r")
        cleaned = self._strip_ansi(original)
        line_type = self._classify(cleaned)
        cleaned, line_type = self._handler.filter_line(cleaned, line_type)
        cleaned = cleaned.strip()
        return CleanedLine(original=original, cleaned=cleaned, line_type=line_type, agent=self.agent)

    def clean_batch(self, lines: list[str]) -> list[CleanedLine]:
        results: list[CleanedLine] = []
        state = _FilterState()
        for line in lines:
            cleaned = self.clean_line(line)
            ansi_stripped = self._strip_ansi(line)
            original_type = self._classify(ansi_stripped)
            cleaned, state = self._apply_filter_state(
                cleaned=cleaned, raw_line=line, ansi_stripped=ansi_stripped,
                original_type=original_type, state=state,
            )
            results.append(cleaned)
        return results

    def _apply_filter_state(
        self,
        *,
        cleaned: CleanedLine,
        raw_line: str,
        ansi_stripped: str,
        original_type: LineType,
        state: _FilterState,
    ) -> tuple[CleanedLine, _FilterState]:
        is_typing = self._is_typing_line(ansi_stripped)
        is_input_header = _INPUT_HEADER_RE.match(ansi_stripped) is not None
        blankable = {LineType.CONTENT, LineType.CONTINUATION}
        if state.from_typing:
            blankable |= {LineType.BULLET, LineType.SEPARATOR, LineType.INPUT_MARKER}
        was_blanked = False
        if state.active and cleaned.cleaned and cleaned.line_type in blankable:
            cleaned = CleanedLine(cleaned.original, "", LineType.EMPTY, cleaned.agent)
            was_blanked = True
        if is_typing or original_type == LineType.INPUT_MARKER or is_input_header:
            state.active = True
            if not state.from_typing:
                state.from_typing = is_typing or is_input_header
        elif was_blanked:
            pass
        elif not state.from_typing and cleaned.line_type != original_type and original_type in (LineType.CONTENT, LineType.CONTINUATION) or not state.from_typing and original_type not in (LineType.CONTENT, LineType.CONTINUATION) and not ansi_stripped.isspace():
            state.active = False
            state.from_typing = False
        return cleaned, state

    def _is_typing_line(self, ansi_stripped: str) -> bool:
        return self._handler.is_typing_line(ansi_stripped)

    def get_visible(self, lines: list[str]) -> list[str]:
        return [c.cleaned for c in self.clean_batch(lines) if c.is_visible and c.cleaned]

    def _strip_ansi(self, text: str) -> str:
        return ANSI_ESCAPE.sub("", text).replace("\x00", "")

    def _classify(self, line: str) -> LineType:
        stripped = line.strip()
        if not stripped:
            return LineType.EMPTY
        sep_count = sum(1 for c in stripped if c in self._SEPARATOR_CHARS)
        if sep_count / len(stripped) >= self._SEPARATOR_RATIO:
            return LineType.SEPARATOR
        if line[0] in " \t":
            return LineType.CONTINUATION
        if line[0] in self._BULLET_CHARS:
            return LineType.BULLET
        for marker in self._handler.PROMPT_MARKERS:
            if line.startswith(marker):
                return LineType.PROMPT_MARKER
        if "✨" in line:
            return LineType.INPUT_MARKER
        return LineType.CONTENT


def clean_logs(lines: list[str], agent: str = "generic") -> list[CleanedLine]:
    return _get_cleaner(agent).clean_batch(lines)


def get_visible_logs(lines: list[str], agent: str = "generic") -> list[str]:
    return _get_cleaner(agent).get_visible(lines)

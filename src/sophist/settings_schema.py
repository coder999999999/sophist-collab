"""Settings → Advanced → All settings, generated from the config models.

Each entry below names a config path and says how to present it (label,
one-line help, group) and whether it applies to the running app (`live`)
or at the next start. Everything else, including type, choices, range and
default, is read from the pydantic models in config.py. A new knob shows
up in the UI by adding one line here, and the UI can't disagree with the
YAML because both come from the same model. (The demo fixture embeds the
generated schema; tests/test_settings_schema.py says when to regenerate.)

`live` is only set where the running code reads the value from the shared
Config object each time it's used (the fast lane's cadence, lane token
limits, gate thresholds). Everything else needs a restart, and the UI
says so.
"""

from __future__ import annotations

import types
from dataclasses import dataclass
from typing import Any, Literal, Union, get_args, get_origin

from annotated_types import Ge, Gt, Le, Lt
from pydantic import BaseModel, ValidationError
from pydantic.fields import FieldInfo

from .config import Config
from .user_settings import deep_merge


@dataclass(frozen=True)
class SettingUI:
    path: str
    label: str
    help: str
    group: str
    live: bool = False


GROUPS: tuple[tuple[str, str], ...] = (
    ("brain", "Brain"),
    ("speech", "Speech to text"),
    ("speakers", "Speakers"),
    ("app", "App"),
)

SETTINGS: tuple[SettingUI, ...] = (
    # Brain: read from the shared config on every round, so live.
    SettingUI("brain.fast.min_new_words", "New words per round",
              "The fast lane runs after this many new words (or a finished turn).", "brain", live=True),
    SettingUI("brain.fast.max_interval_seconds", "Longest wait between rounds",
              "Seconds before the fast lane runs anyway when there's new text.", "brain", live=True),
    SettingUI("brain.fast.min_topic_gap_seconds", "Topic line holds for",
              "Seconds the topic line stays put before it can change again.", "brain", live=True),
    SettingUI("brain.fast.buffer_lines", "Lines per round",
              "How many recent transcript lines the fast lane reads each round.", "brain", live=True),
    SettingUI("brain.fast.max_tokens", "Fast lane reply limit",
              "Most tokens a fast-lane reply may use.", "brain", live=True),
    SettingUI("brain.deep.max_tokens", "Deep lane reply limit",
              "Most tokens a look-up or fact-check reply may use.", "brain", live=True),
    SettingUI("brain.fast.temperature", "Fast lane temperature",
              "Higher is looser wording; the default keeps it steady.", "brain", live=True),
    SettingUI("brain.deep.temperature", "Deep lane temperature",
              "Higher is looser wording; the default keeps it steady.", "brain", live=True),
    SettingUI("brain.jev.lookup_threshold", "Jev: look-up confidence",
              "How sure the Jev gate must be before it looks something up.", "brain", live=True),
    SettingUI("brain.jev.play_threshold", "Jev: suggestion confidence",
              "How sure the Jev gate must be before it offers a suggestion.", "brain", live=True),
    SettingUI("brain.timeout_seconds", "Model call timeout",
              "Seconds before a model call is given up on.", "brain"),
    SettingUI("brain.providers.ollama.num_ctx", "Ollama context size",
              "Tokens of context per local call. Bigger uses more GPU memory.", "brain"),
    # Speech: the capture pipeline is built once at start.
    SettingUI("transcription.backend", "Speech-to-text engine",
              "Parakeet is faster at the same accuracy; Whisper is the fallback.", "speech"),
    SettingUI("transcription.partials", "Show words as they're heard",
              "A provisional line while someone is still talking. Uses a little more GPU.", "speech"),
    SettingUI("transcription.vad_silence_seconds", "Pause that ends a chunk",
              "Seconds of silence before speech is sent to be transcribed.", "speech"),
    SettingUI("transcription.min_chunk_seconds", "Shortest chunk for speaker labels",
              "Shorter speech skips the diarizer and goes to the last speaker.", "speech"),
    # Speakers
    SettingUI("capture.mic_display_name", "Your name",
              "How your own lines are labelled in the transcript.", "speakers"),
    SettingUI("diarization.max_speakers", "Most speakers expected",
              "Helps keep speaker labels stable. Empty lets the diarizer decide.", "speakers"),
    SettingUI("diarization.embedding_threshold", "Voice match strictness",
              "Lower merges different people into one label; higher splits one person into several.", "speakers"),
    SettingUI("discord.enabled", "Discord speaker names",
              "Read who's talking from your Discord app on Discord calls.", "speakers"),
    # App
    SettingUI("collab.line_tags.enabled", "Line tags feature",
              "Offer joking, sarcastic and feeling tags in Settings → Conversation. Off removes the feature.", "app"),
    SettingUI("server.auto_open_browser", "Open the browser at start",
              "Open this page when you run sophist start.", "app"),
    SettingUI("performance.priority", "Process priority",
              "Below normal keeps games and the call itself smooth.", "app"),
    SettingUI("logging.level", "Log detail",
              "DEBUG shows speaker-match scores and every model call.", "app"),
)

BY_PATH = {s.path: s for s in SETTINGS}


class SettingsSchemaError(ValueError):
    """A change that must be rejected; `str(e)` is the 400 detail."""


def _field(path: str) -> FieldInfo:
    model: type[BaseModel] = Config
    parts = path.split(".")
    for part in parts[:-1]:
        model = model.model_fields[part].annotation  # type: ignore[assignment]
    return model.model_fields[parts[-1]]


def get_value(cfg: BaseModel, path: str) -> Any:
    obj: Any = cfg
    for part in path.split("."):
        obj = getattr(obj, part)
    return obj


def set_value(cfg: BaseModel, path: str, value: Any) -> None:
    """In place, on the shared object the running code reads."""
    *parents, leaf = path.split(".")
    obj: Any = cfg
    for part in parents:
        obj = getattr(obj, part)
    setattr(obj, leaf, value)


def _kind(annotation: Any) -> tuple[str, list[Any] | None, bool]:
    """(type, choices, nullable) for the annotations the registry uses."""
    nullable = False
    if get_origin(annotation) in (Union, types.UnionType):
        args = [a for a in get_args(annotation) if a is not type(None)]
        nullable = len(args) < len(get_args(annotation))
        annotation = args[0]
    if get_origin(annotation) is Literal:
        return "choice", list(get_args(annotation)), nullable
    if annotation is bool:
        return "bool", None, nullable
    if annotation is int:
        return "int", None, nullable
    if annotation is float:
        return "float", None, nullable
    return "str", None, nullable


def _bounds(info: FieldInfo) -> tuple[float | None, float | None]:
    lo = hi = None
    for m in info.metadata:
        if isinstance(m, Ge | Gt):
            lo = m.ge if isinstance(m, Ge) else m.gt
        elif isinstance(m, Le | Lt):
            hi = m.le if isinstance(m, Le) else m.lt
    return lo, hi  # type: ignore[return-value]


def describe(cfg: Config, *, saved: set[str], pending: dict[str, Any]) -> dict[str, Any]:
    """The whole list, grouped, with current values.

    `saved`: paths overridden in settings.yaml. `pending`: paths changed
    this session that apply at the next start (value shown is the saved one).
    """
    groups: dict[str, list[dict[str, Any]]] = {gid: [] for gid, _ in GROUPS}
    for s in SETTINGS:
        info = _field(s.path)
        kind, choices, nullable = _kind(info.annotation)
        lo, hi = _bounds(info)
        default = info.get_default(call_default_factory=True)
        groups[s.group].append({
            "path": s.path,
            "label": s.label,
            "help": s.help,
            "type": kind,
            "choices": choices,
            "nullable": nullable,
            "min": lo,
            "max": hi,
            "default": default,
            "value": pending.get(s.path, get_value(cfg, s.path)),
            "live": s.live,
            "saved": s.path in saved,
            "restart_pending": s.path in pending,
        })
    return {
        "groups": [{"id": gid, "label": label, "fields": groups[gid]} for gid, label in GROUPS],
        "restart_pending": sorted(pending),
    }


def validate_changes(cfg: Config, changes: dict[str, Any]) -> dict[str, Any]:
    """Check `changes` ({path: value}) against the models. Returns the
    validated values (coerced, e.g. 8 → 8.0), or raises with a sentence
    naming the setting."""
    unknown = [p for p in changes if p not in BY_PATH]
    if unknown:
        raise SettingsSchemaError(f"{unknown[0]} can't be changed from Settings.")
    try:
        checked = Config.model_validate(deep_merge(cfg.model_dump(by_alias=True), as_tree(changes)))
    except ValidationError as e:
        err = e.errors()[0]
        path = ".".join(str(p) for p in err["loc"])
        label = BY_PATH[path].label if path in BY_PATH else path
        raise SettingsSchemaError(f"{label} {_friendly(err)}.") from None
    return {path: get_value(checked, path) for path in changes}


def _friendly(err: Any) -> str:
    """Pydantic's error as the end of a sentence that starts with the label."""
    c = err.get("ctx") or {}
    match err["type"]:
        case "greater_than_equal":
            return f"must be at least {c['ge']}"
        case "greater_than":
            return f"must be more than {c['gt']}"
        case "less_than_equal":
            return f"must be at most {c['le']}"
        case "less_than":
            return f"must be less than {c['lt']}"
        case "int_parsing" | "int_from_float" | "int_type":
            return "must be a whole number"
        case "float_parsing" | "float_type":
            return "must be a number"
        case "bool_parsing" | "bool_type":
            return "must be on or off"
        case "literal_error":
            return f"must be one of: {c.get('expected', '')}"
        case _:
            return f"isn't valid ({err['msg']})"


def as_tree(changes: dict[str, Any]) -> dict[str, Any]:
    tree: dict[str, Any] = {}
    for path, value in changes.items():
        node = tree
        *parents, leaf = path.split(".")
        for part in parents:
            node = node.setdefault(part, {})
        node[leaf] = value
    return tree

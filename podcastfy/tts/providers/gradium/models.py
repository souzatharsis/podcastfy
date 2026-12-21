"""Messages of Gradium's full-duplex TTS WebSocket protocol.

Guide: https://docs.gradium.ai/guides/full-duplex-tts
Reference: https://docs.gradium.ai/api-reference/endpoint/tts-websocket
"""

import base64
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Union


# Client -> server


@dataclass(frozen=True)
class Setup:
    """Opens the session: speaker 0 is `voice_id`, speaker 1 the additional voice."""

    model_name: str
    voice_id: str
    additional_voice_ids: List[str]
    output_format: str = "pcm"
    json_config: Optional[Dict[str, Any]] = None
    log_level: Optional[str] = "warning"

    def to_json(self) -> str:
        msg: Dict[str, Any] = {
            "type": "setup",
            "model_name": self.model_name,
            "voice_id": self.voice_id,
            "additional_voice_ids": list(self.additional_voice_ids),
            "output_format": self.output_format,
        }
        if self.json_config:
            msg["json_config"] = dict(self.json_config)
        if self.log_level:
            msg["log_level"] = self.log_level
        return json.dumps(msg)


@dataclass(frozen=True)
class Text:
    """One line of the script. A new turn starts whenever `speaker_id` changes."""

    text: str
    speaker_id: int

    def to_json(self) -> str:
        return json.dumps({"type": "text", "text": self.text, "speaker_id": self.speaker_id})


@dataclass(frozen=True)
class EndOfStream:
    """Sent by the client after the last line, and by the server after the last audio."""

    def to_json(self) -> str:
        return json.dumps({"type": "end_of_stream"})


# Server -> client


@dataclass(frozen=True)
class Ready:
    request_id: Optional[str]
    sample_rate: int
    text_stream_names: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class Audio:
    """A chunk of 16-bit mono PCM. The mixed conversation is stream 0."""

    pcm: bytes
    stream_id: int = 0


@dataclass(frozen=True)
class Word:
    """A word as it is spoken, with its timing in the output audio."""

    text: str
    stream_id: int
    start_s: float
    stop_s: float


@dataclass(frozen=True)
class Error:
    message: str


@dataclass(frozen=True)
class Log:
    """Diagnostics requested with `log_level`; never ends the session."""

    level: str
    message: str


ServerMessage = Union[Ready, Audio, Word, Error, Log, EndOfStream]


class MalformedMessage(ValueError):
    pass


def parse_server_message(raw: Union[str, bytes]) -> Optional[ServerMessage]:
    """Parse one server message; `None` for message types this client does not use."""
    try:
        msg = json.loads(raw)
        kind = msg.get("type")
        if kind == "ready":
            return Ready(
                request_id=msg.get("request_id"),
                sample_rate=int(msg["sample_rate"]),
                text_stream_names=list(msg.get("text_stream_names", [])),
            )
        if kind == "audio":
            return Audio(pcm=base64.b64decode(msg["audio"]), stream_id=int(msg.get("stream_id", 0)))
        if kind == "text":
            return Word(
                text=msg.get("text", ""),
                stream_id=int(msg.get("stream_id", 0)),
                start_s=float(msg.get("start_s", 0.0)),
                stop_s=float(msg.get("stop_s", 0.0)),
            )
        if kind == "error":
            return Error(message=str(msg.get("message", "unknown error")))
        if kind == "log":
            return Log(level=str(msg.get("level", "info")), message=str(msg.get("message", "")))
        if kind == "end_of_stream":
            return EndOfStream()
        return None
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise MalformedMessage(f"malformed Gradium TTS message: {raw[:200]!r}") from e

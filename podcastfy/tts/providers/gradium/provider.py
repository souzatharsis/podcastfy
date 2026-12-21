"""Gradium full-duplex TTS provider.

Gradium's full-duplex model voices both hosts in one WebSocket session.
Each speaker hears the other while speaking, so hand-overs, overlaps and
backchannels come out like a real conversation instead of spliced monologues.
That means the whole transcript goes through a single session and comes back
as one mixed audio stream: this provider does not voice turns independently.

Guide: https://docs.gradium.ai/guides/full-duplex-tts
Text tags: https://docs.gradium.ai/guides/conversation-tags
Reference: https://docs.gradium.ai/api-reference/endpoint/tts-websocket
"""

import asyncio
import io
import logging
import re
import wave
from concurrent.futures import ThreadPoolExecutor
from typing import Any, ClassVar, Dict, List, Optional, Tuple

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from ...base import TTSProvider
from .models import (
    Audio,
    EndOfStream,
    Error,
    Log,
    MalformedMessage,
    Ready,
    Setup,
    Text,
    Word,
    parse_server_message,
)

logger = logging.getLogger(__name__)

DEFAULT_HOST = "api.gradium.ai"
DEFAULT_MODEL = "full-duplex-tts"
_TTS_PATH = "/api/speech/tts"

# (speaker_id, text): 0 is Person1 / `voice`, 1 is Person2 / `voice2`.
Turn = Tuple[int, str]

_OPENING_TAG = re.compile(r"<Person([12])>")
_EMPHASIS = re.compile(r"<emphasis\b[^>]*>(.*?)</emphasis>", re.DOTALL)
# Markup is `<name ...>`, `</name>` or `<name/>`; a bare `<` or `>` in the
# text (`A < B and C > D`) is not.
_MARKUP = r"</?[A-Za-z][\w:.-]*(?:\s[^<>]*)?/?>"
# Any markup except Gradium's `<break time="..."/>`, which the model honours.
_UNSUPPORTED_TAG = re.compile(r"(?!<break\b)" + _MARKUP)
_TAG = re.compile(f"({_MARKUP})")
_BREAK = re.compile(r"\s*(<break\b[^>]*>)\s*")
# The model reads only . , ? ! well: quote marks and brackets make the voice
# stop around them, and colons or semicolons read better as a comma.
_QUOTES = re.compile(r"[\"“”()]")
_CLAUSE_MARK = re.compile(r"\s*[;:](?=\s|$)")
# Constructs that fail the whole session (see the conversation tags guide):
# - a reaction (`[[oh wow]]`) opening a line, or two reactions on one word;
# - a tag or `<`, `>`, `~` inside a reaction (`~` is dropped everywhere);
# - a level on a sound tag (`[laughter:2]`), or a non-numeric level on an
#   emotion (`[sad:high]`).
_NESTED_REACTION = re.compile(r"\[\[([^\[\]]*)\]\]")
_INNER_TAG = re.compile(r"\[[^\[\]]*\]")
_STACKED_REACTIONS = re.compile(r"(\[\[[^\]]*\]\])(?:\s*\[\[[^\]]*\]\])+")
_LEADING_REACTION = re.compile(r"^(?:\s*\[\[[^\]]*\]\])+")
_SOUND_LEVEL = re.compile(
    r"\[(laughter|breath|throat_clear|sigh|cough|sneeze|sniff|throatclearing|lipsmack|groan):[^\]]*\]"
)
_BAD_LEVEL = re.compile(r"\[([a-z_]+):(?!\s*\d*\.?\d+\s*\])[^\[\]]*\]")
_HOST = re.compile(r"^[A-Za-z0-9.-]+(?::\d+)?$")


def _transcript_to_turns(text: str, ending_message: str = "") -> List[Turn]:
    """Turn a Podcastfy transcript into the ordered list of lines to voice.

    LLM transcripts are not well-formed XML (a `<Person1>` turn closed by
    `</Person2>` is common), so turns are delimited by opening tags only and
    any closing tag is dropped with the rest of the markup.
    """
    parts = _OPENING_TAG.split(text)
    # parts = [preamble, "1", content, "2", content, ...]
    turns: List[Turn] = []
    for speaker, content in zip(parts[1::2], parts[2::2]):
        line = _clean_line(content)
        if line:
            turns.append((int(speaker) - 1, line))

    # Same convention as the per-turn providers (`TTSProvider.split_qa`):
    # Person2 closes the show when Person1 had the last word.
    ending = _clean_line(ending_message)
    if ending and turns and turns[-1][0] == 0:
        turns.append((1, ending))
    return turns


def _clean_line(content: str) -> str:
    line = _EMPHASIS.sub(lambda m: f"**{m.group(1).strip()}**" if m.group(1).strip() else "", content)
    line = _UNSUPPORTED_TAG.sub(" ", line)
    # Odd parts are the remaining tags, whose attribute quotes must stay.
    parts = _TAG.split(line)
    line = "".join(
        p if i % 2 else _CLAUSE_MARK.sub(",", _QUOTES.sub("", p).replace("~", "")) for i, p in enumerate(parts)
    )
    # A break must stand apart from the words around it.
    line = _BREAK.sub(r" \1 ", line)
    line = _clean_reactions(line)
    line = _STACKED_REACTIONS.sub(r"\1", line)
    line = _SOUND_LEVEL.sub(r"[\1]", line)
    line = _BAD_LEVEL.sub(r"[\1]", line)
    line = _LEADING_REACTION.sub("", line.strip())
    return " ".join(line.split())


def _clean_reactions(line: str) -> str:
    """Reduce every `[[...]]` reaction, however nested, to plain words."""
    out: List[str] = []
    i = 0
    while (start := line.find("[[", i)) != -1:
        out.append(line[i:start])
        depth, j = 0, start
        while j < len(line):
            depth += {"[": 1, "]": -1}.get(line[j], 0)
            j += 1
            if depth == 0:
                break
        if depth:  # unbalanced: drop the opening brackets, keep the words
            i = start + 2
            continue
        inner = line[start + 2 : j - 2]
        # Words of a nested reaction stay; tags and stray symbols go.
        while _NESTED_REACTION.search(inner):
            inner = _NESTED_REACTION.sub(r" \1 ", inner)
        inner = re.sub(r"[\[\]<>]", " ", _INNER_TAG.sub(" ", inner))
        words = " ".join(inner.split())
        out.append(f"[[{words}]]" if words else "")
        i = j
    out.append(line[i:])
    return "".join(out)


def _tts_url(host: str, scheme: str = "wss") -> str:
    """Build the WebSocket URL from the host users configure, e.g. `api.gradium.ai`."""
    if not _HOST.match(host or ""):
        raise ValueError(
            f"Gradium `host` must be a host name such as {DEFAULT_HOST!r}, without scheme or path; got {host!r}"
        )
    return f"{scheme}://{host}{_TTS_PATH}"


def _pcm_to_wav(pcm: bytes, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


class GradiumTTS(TTSProvider):
    """Voices a whole two-host transcript in one Gradium full-duplex session."""

    WS_SCHEME: ClassVar[str] = "wss"
    # Audio streams in roughly real time, so a minute without audio or words
    # means the session is stuck rather than slow. Warnings don't count.
    IDLE_TIMEOUT_S: ClassVar[float] = 60.0
    # Whole-session bound. Speech runs at about 0.4 s per word, so this leaves
    # ample room for a 2,000-word, 7-minute episode while still catching a
    # session that keeps trickling messages without finishing.
    SESSION_BASE_S: ClassVar[float] = 120.0
    SESSION_PER_WORD_S: ClassVar[float] = 1.2
    # The last word must end inside the audio we received, give or take.
    TRUNCATION_TOLERANCE_S: ClassVar[float] = 1.0

    def __init__(self, api_key: Optional[str] = None, model: Optional[str] = None):
        if not api_key:
            raise ValueError("Gradium TTS requires an API key: set GRADIUM_API_KEY.")
        self.api_key = api_key
        # The factory passes the provider name here; the Gradium model name
        # comes from the conversation config at call time.
        self.model = model or DEFAULT_MODEL

    def get_supported_tags(self) -> List[str]:
        return ["break"]

    def generate_audio(
        self,
        text: str,
        voice: str,
        model: str,
        voice2: Optional[str] = None,
        ending_message: str = "",
        json_config: Optional[Dict[str, Any]] = None,
        host: str = DEFAULT_HOST,
    ) -> bytes:
        """Voice a full `<Person1>`/`<Person2>` transcript.

        Returns a mono 16-bit WAV file containing both voices, mixed.
        """
        self.validate_parameters(text, voice, model)
        if not voice2:
            raise ValueError("Gradium full-duplex TTS needs a second voice for Person2")
        if json_config and json_config.get("separate_output_streams"):
            # One stream per speaker would need mixing; the mixed stream is
            # what a podcast wants, so refuse rather than drop a host.
            raise ValueError("Gradium `separate_output_streams` is not supported: Podcastfy needs the mixed stream")
        url = _tts_url(host, self.WS_SCHEME)
        turns = _transcript_to_turns(text, ending_message)
        if not turns:
            raise ValueError("Transcript has no <Person1>/<Person2> turns to voice")

        setup = Setup(model_name=model, voice_id=voice, additional_voice_ids=[voice2], json_config=json_config)
        pcm, sample_rate = _run_sync(lambda: self._voice_within_deadline(url, setup, turns))
        return _pcm_to_wav(pcm, sample_rate)

    async def _voice_within_deadline(self, url: str, setup: Setup, turns: List[Turn]) -> Tuple[bytes, int]:
        words = sum(len(line.split()) for _, line in turns)
        deadline_s = self.SESSION_BASE_S + self.SESSION_PER_WORD_S * words
        session_timeout = asyncio.timeout(deadline_s)
        try:
            async with session_timeout:
                return await self._voice(url, setup, turns)
        except TimeoutError:
            if not session_timeout.expired():
                raise  # e.g. the connection itself timed out
            raise RuntimeError(f"Gradium TTS did not finish {words} words within {deadline_s:.0f} s")

    async def _voice(self, url: str, setup: Setup, turns: List[Turn]) -> Tuple[bytes, int]:
        loop = asyncio.get_running_loop()
        pcm = bytearray()
        ready: Optional[Ready] = None
        last_word_stop_s = 0.0
        last_progress = loop.time()

        async with connect(url, additional_headers={"x-api-key": self.api_key}, max_size=None) as ws:
            await ws.send(setup.to_json())
            while True:
                request_id = ready.request_id if ready else None
                idle_left = last_progress + self.IDLE_TIMEOUT_S - loop.time()
                try:
                    raw = await asyncio.wait_for(ws.recv(), max(idle_left, 0))
                except asyncio.TimeoutError:
                    raise RuntimeError(
                        f"Gradium TTS made no progress for {self.IDLE_TIMEOUT_S:.0f} s (request_id={request_id})"
                    )
                except ConnectionClosed as e:
                    # Never hand back a podcast that silently stops mid-way.
                    raise RuntimeError(
                        f"Gradium TTS closed the session before the end of the conversation "
                        f"(request_id={request_id}): {e}"
                    ) from e

                try:
                    msg = parse_server_message(raw)
                except MalformedMessage as e:
                    raise RuntimeError(f"{e} (request_id={request_id})") from e

                if isinstance(msg, Ready):
                    ready = msg
                    # The server may list extra streams, but needs one per voice.
                    if len(msg.text_stream_names) < 2:
                        raise RuntimeError(
                            f"Gradium TTS opened {msg.text_stream_names} instead of two speakers "
                            f"(request_id={msg.request_id})"
                        )
                    for speaker_id, line in turns:
                        await ws.send(Text(text=line, speaker_id=speaker_id).to_json())
                    await ws.send(EndOfStream().to_json())
                elif isinstance(msg, Audio):
                    last_progress = loop.time()
                    # Mixed output is a single stream; ignore anything else.
                    if msg.stream_id == 0:
                        pcm += msg.pcm
                elif isinstance(msg, Word):
                    last_progress = loop.time()
                    last_word_stop_s = max(last_word_stop_s, msg.stop_s)
                elif isinstance(msg, Error):
                    raise RuntimeError(f"Gradium TTS error (request_id={request_id}): {msg.message}")
                elif isinstance(msg, Log):
                    # e.g. a skipped tag or an unused json_config key.
                    level = logging.getLevelName(msg.level.upper())
                    logger.log(level if isinstance(level, int) else logging.INFO, "Gradium TTS: %s", msg.message)
                elif isinstance(msg, EndOfStream):
                    break

        if ready is None:
            raise RuntimeError("Gradium TTS ended the session before it was ready")
        audio_s = len(pcm) / 2 / ready.sample_rate
        if not pcm or audio_s + self.TRUNCATION_TOLERANCE_S < last_word_stop_s:
            raise RuntimeError(
                f"Gradium TTS returned {audio_s:.1f} s of audio for words spoken until "
                f"{last_word_stop_s:.1f} s (request_id={ready.request_id})"
            )
        return bytes(pcm), ready.sample_rate


def _run_sync(make_coro):
    """Run a coroutine from synchronous code, even inside a running event loop.

    Podcastfy is called from plain scripts and from notebooks; `asyncio.run`
    refuses to start while a loop is running, so in that case the session runs
    on a private loop in a worker thread. Like every provider here, the call
    blocks until the episode is voiced.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(make_coro())
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(make_coro())).result()

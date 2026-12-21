"""Gradium full-duplex TTS provider, against a local fake of the Gradium TTS WebSocket."""

import asyncio
import base64
import io
import json
import threading
import wave
from contextlib import contextmanager
from typing import Dict, List, Optional

import pytest
from websockets.asyncio.server import serve

from podcastfy.tts.providers.gradium import GradiumTTS
from podcastfy.tts.providers.gradium.provider import _transcript_to_turns as transcript_to_turns

SAMPLE_RATE = 24000
# Each spoken line comes back as one second of a distinct sample value, with
# word timings inside that second, like the real server's mixed stream.
LINE_BYTES = 2 * SAMPLE_RATE
SHORT_SCRIPT = "<Person1>Hi there.</Person1><Person2>Hello.</Person2>"


class FakeGradium:
    """Speaks the Gradium TTS protocol: setup -> ready, text lines -> audio and words."""

    def __init__(
        self,
        error: Optional[str] = None,
        close_before_end: bool = False,
        audio_lines: Optional[int] = None,
        stall_with_warnings: bool = False,
    ):
        self.error = error  # answer the setup with this error instead of ready
        self.close_before_end = close_before_end
        self.audio_lines = audio_lines  # send audio for only the first N lines
        self.stall_with_warnings = stall_with_warnings
        self.sessions: List[Dict] = []  # what each connection sent
        self.audio = bytearray()  # what the last session sent back

    async def handle(self, ws):
        session = {"headers": dict(ws.request.headers), "setup": None, "lines": []}
        self.sessions.append(session)
        session["setup"] = json.loads(await ws.recv())
        if self.error:
            await ws.send(json.dumps({"type": "error", "message": self.error, "code": 1011}))
            return
        await ws.send(json.dumps({"type": "ready", "request_id": "req-1", "sample_rate": SAMPLE_RATE,
                                  "text_stream_names": ["speaker_0", "speaker_1"], "audio_stream_names": ["tts"]}))
        while (msg := json.loads(await ws.recv()))["type"] != "end_of_stream":
            session["lines"].append(msg)

        if self.stall_with_warnings:  # alive, but never voices anything
            while True:
                await ws.send(json.dumps({"type": "log", "level": "warning", "message": "still here"}))
                await asyncio.sleep(0.02)

        self.audio = bytearray()
        for i, line in enumerate(session["lines"]):
            if self.audio_lines is None or i < self.audio_lines:
                chunk = bytes([i % 256]) * LINE_BYTES
                self.audio += chunk
                await ws.send(json.dumps({"type": "audio", "audio": base64.b64encode(chunk).decode()}))
            words = line["text"].split()
            for j, word in enumerate(words):
                start = i + j / len(words)
                await ws.send(json.dumps({"type": "text", "text": word, "stream_id": line["speaker_id"],
                                          "start_s": start, "stop_s": start + 1 / len(words)}))
            if self.close_before_end and i == 0:
                return  # drops the connection mid-conversation
        await ws.send(json.dumps({"type": "end_of_stream"}))


@contextmanager
def running(fake: FakeGradium):
    """Serve `fake` on localhost from a background thread; yields its host."""
    ready = threading.Event()
    state = {}

    async def main():
        async with serve(fake.handle, "127.0.0.1", 0) as server:
            state["host"] = f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
            state["loop"] = asyncio.get_running_loop()
            state["stop"] = state["loop"].create_future()
            ready.set()
            await state["stop"]

    def serve_in_thread():
        try:
            asyncio.run(main())
        except BaseException as e:  # e.g. localhost binding refused
            state["error"] = e
            ready.set()

    thread = threading.Thread(target=serve_in_thread, daemon=True)
    thread.start()
    if not ready.wait(5):
        raise RuntimeError("fake Gradium server did not start within 5 s")
    if "error" in state:
        raise RuntimeError("fake Gradium server failed to start") from state["error"]
    try:
        yield state["host"]
    finally:
        state["loop"].call_soon_threadsafe(state["stop"].set_result, None)
        thread.join(5)


def voice(host: str, text: str, ending_message: str = "", json_config: Optional[dict] = None) -> bytes:
    tts = GradiumTTS(api_key="test-key")
    return tts.generate_audio(text, voice="voice-a", model="full-duplex-tts", voice2="voice-b",
                              ending_message=ending_message, json_config=json_config, host=host)


def read_wav(data: bytes):
    with wave.open(io.BytesIO(data)) as w:
        return w.getframerate(), w.getnchannels(), w.readframes(w.getnframes())


@pytest.fixture(autouse=True)
def plain_websocket_and_no_retry_delay(monkeypatch):
    monkeypatch.setattr(GradiumTTS, "WS_SCHEME", "ws")  # the fake has no TLS


# Podcastfy transcripts come from an LLM: closing tags are often wrong and
# carry SSML the model can't read. The whole show must still go out as one
# session, in order, with the right speaker on each line and only markup
# Gradium understands, and come back as a playable WAV of everything voiced.
def test_voices_the_whole_transcript_in_one_session():
    transcript = """
    <Person1>Welcome to the show. Today: "podcasts" (all of them), and why they <emphasis>matter</emphasis>.</Person2>
    <Person2><prosody rate="90%">Okay,</prosody> I'll bite;<break time="0.5s"/>Why?</Person2>
    <Person1>Because they are audio on demand!</Person1>
    """
    fake = FakeGradium()
    with running(fake) as host:
        wav = voice(host, transcript, ending_message="See you next time!", json_config={"padding_bonus": -0.75})

    [session] = fake.sessions
    assert session["headers"]["x-api-key"] == "test-key"
    assert session["setup"] == {"type": "setup", "model_name": "full-duplex-tts", "voice_id": "voice-a",
                                "additional_voice_ids": ["voice-b"], "output_format": "pcm",
                                "json_config": {"padding_bonus": -0.75}, "log_level": "warning"}
    assert [(m["speaker_id"], m["text"]) for m in session["lines"]] == [
        (0, "Welcome to the show. Today, podcasts all of them, and why they **matter**."),
        (1, 'Okay, I\'ll bite, <break time="0.5s"/> Why?'),
        (0, "Because they are audio on demand!"),
        (1, "See you next time!"),  # Person1 had the last word, Person2 signs off
    ]
    assert read_wav(wav) == (SAMPLE_RATE, 1, bytes(fake.audio))


# These constructs fail the whole session server-side, so none may reach it,
# whether they come from the transcript or from the configured ending message.
@pytest.mark.parametrize("line, sent", [
    ("[[yeah]] So it begins.", "So it begins."),  # reaction opening a line
    ("Sure,~ why not~", "Sure, why not"),  # glue marks
    ("[laughter:2] Fine.", "[laughter] Fine."),  # level on a sound
    ("[sigh:0.5] Fine.", "[sigh] Fine."),
    ("[sad:high] Fine. [whispering:0.8] Or not.", "[sad] Fine. [whispering:0.8] Or not."),  # non-numeric level
    ("Really,[[oh]][[wow]] two.", "Really,[[oh]] two."),  # two reactions on one word
    ("Big,[[[dramatic] wow]] news.", "Big,[[wow]] news."),  # tag inside a reaction
    ("Odd,[[[happy]]] one.", "Odd, one."),  # nothing left of the reaction
    ("Hi,[[oh [[wow]] there]] yes.", "Hi,[[oh wow there]] yes."),  # reaction inside a reaction
    ("Real,[[mhm]] reactions stay.", "Real,[[mhm]] reactions stay."),
])
def test_session_breaking_syntax_never_reaches_the_server(line, sent):
    assert transcript_to_turns(f"<Person1>{line}</Person1>") == [(0, sent)]
    assert transcript_to_turns("<Person1>Bye.</Person1>", ending_message=line) == [(0, "Bye."), (1, sent)]


# Comparison signs are text, not markup: nothing between them may be lost.
@pytest.mark.parametrize("line", ["A < B and C > D.", "Keep x<5 and y>3 apart."])
def test_comparison_signs_are_not_markup(line):
    assert transcript_to_turns(f"<Person1>{line}</Person1>") == [(0, line)]


# With one audio stream per speaker, keeping stream 0 would silently drop
# Person2, so the option is refused before any session opens.
def test_refuses_separate_output_streams():
    fake = FakeGradium()
    with running(fake) as host, pytest.raises(ValueError, match="separate_output_streams"):
        voice(host, SHORT_SCRIPT, json_config={"separate_output_streams": True})
    assert fake.sessions == []


# A blank ending message would otherwise be sent as an empty line.
def test_blank_ending_message_adds_no_line():
    assert transcript_to_turns("<Person1>Bye.</Person1>", ending_message="  ") == [(0, "Bye.")]


# Users configure the host; a pasted URL would build a wrong endpoint.
def test_api_must_be_a_host_name():
    with pytest.raises(ValueError, match="host name"):
        voice("wss://api.gradium.ai/api/speech/tts", SHORT_SCRIPT)


# Server errors are not interpreted or retried: the caller sees Gradium's own
# message, from a single session.
def test_server_error_reaches_the_caller_unchanged():
    fake = FakeGradium(error="No worker currently available. Please try again.")
    with running(fake) as host, pytest.raises(RuntimeError) as raised:
        voice(host, SHORT_SCRIPT)
    assert str(raised.value).endswith(": No worker currently available. Please try again.")
    assert len(fake.sessions) == 1


# A session that reports words but delivers no audio, or only part of it, must
# not be saved as a silent or cut-off episode.
@pytest.mark.parametrize("audio_lines", [0, 1])
def test_fails_when_audio_is_missing_or_truncated(audio_lines):
    with running(FakeGradium(audio_lines=audio_lines)) as host, pytest.raises(RuntimeError, match="s of audio"):
        voice(host, "<Person1>Hi there.</Person1><Person2>Hello.</Person2><Person1>Bye now.</Person1>")


# A session cut before the server's end_of_stream holds a truncated episode.
def test_fails_when_the_session_ends_early():
    with running(FakeGradium(close_before_end=True)) as host, pytest.raises(RuntimeError, match="closed the session"):
        voice(host, SHORT_SCRIPT)


# A server that keeps the connection alive with warnings but never voices
# anything must time out instead of hanging the podcast forever.
def test_warnings_alone_do_not_count_as_progress(monkeypatch):
    monkeypatch.setattr(GradiumTTS, "IDLE_TIMEOUT_S", 0.3)
    with running(FakeGradium(stall_with_warnings=True)) as host, pytest.raises(RuntimeError, match="no progress"):
        voice(host, SHORT_SCRIPT)


# Same stall, caught by the whole-session bound when idle detection can't.
def test_session_deadline_bounds_a_stalled_session(monkeypatch):
    monkeypatch.setattr(GradiumTTS, "SESSION_BASE_S", 0.3)
    monkeypatch.setattr(GradiumTTS, "SESSION_PER_WORD_S", 0.0)
    with running(FakeGradium(stall_with_warnings=True)) as host, pytest.raises(RuntimeError, match="did not finish"):
        voice(host, SHORT_SCRIPT)


# Podcastfy is used from notebooks, where an event loop is already running and
# `asyncio.run` refuses to start.
def test_works_from_inside_a_running_event_loop():
    fake = FakeGradium()

    async def from_notebook(host):
        return voice(host, SHORT_SCRIPT)

    with running(fake) as host:
        wav = asyncio.run(from_notebook(host))
    assert read_wav(wav)[2] == bytes(fake.audio)


# `tts_model="gradium"` is the user-facing path: the voices, model and session
# options shipped in conversation_config.yaml must reach the server, and the
# whole episode must be written in the configured audio format.
def test_text_to_speech_voices_with_the_shipped_config(tmp_path):
    from pydub import AudioSegment
    from podcastfy.text_to_speech import TextToSpeech

    fake = FakeGradium()
    output = tmp_path / "episode.mp3"
    with running(fake) as host:
        tts = TextToSpeech(model="gradium", api_key="test-key",
                           conversation_config={"text_to_speech": {"gradium": {"host": host}}})
        tts.convert_to_speech(SHORT_SCRIPT, str(output))

    [session] = fake.sessions
    assert session["setup"] == {"type": "setup", "model_name": "full-duplex-tts",
                                "voice_id": "4SZHfMpw-p46Ywgs", "additional_voice_ids": ["ShNU5dzYbQnT1B5z"],
                                "output_format": "pcm", "json_config": {"padding_bonus": -0.75},
                                "log_level": "warning"}
    # Two lines, one second each: losing either would be off by a full second.
    episode = AudioSegment.from_file(output, format="mp3")
    assert episode.duration_seconds == pytest.approx(2.0, abs=0.1)

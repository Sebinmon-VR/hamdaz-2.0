"""Voice notes in the chat: heard, turned into words, answered like typing.

The user, 2026-11-19: "we can do the voice note thing" (in Teams; the OpenAI
key behind the old realtime voice has expired). A voice message, or an audio
file sent in the chat, is fetched like any other file (``files``), turned
into text by Groq's Whisper (the key the app already has), and its words
become the message: the same rules and the same brain as typed words. The
team mixes English with Malayalam and Hindi; Whisper writes what it hears
and the model reads it.

What is heard is kept with the chat by message id, so the next turns of the
conversation see the words, not "(sent a file)". Nothing is stored beyond
that; the audio stays in memory.
"""

from __future__ import annotations

import html
import logging
import re
from typing import Any, Final

import httpx

from app.core.config import Settings

logger = logging.getLogger("hamdaz.itsupport")

#: Groq's speech-to-text, OpenAI-compatible.
URL: Final = "https://api.groq.com/openai/v1/audio/transcriptions"
#: Groq takes up to 25 MB on the free tier; a voice note is far less.
MAX_BYTES: Final = 25 * 1024 * 1024
#: Whisper's prompt: the kind of thing the team says, so it hears "is 256
#: submitted?" and not "S256 is the meter" (2026-11-19, Sebin's first note;
#: auto language had written it in Bengali script).
VOCABULARY: Final = (
    "Is 1958 submitted? Is 257 submitted? What's closing today? Show only not submitted. "
    "Send me the files of 1958. Tell me about 6000156411. Who's on leave today? "
    "Hamdaz presales, RFQ, BCD, tender, costing, supplier quote, ADNOC, Proposals list, "
    "Haleema, Jasna, Vishnu, Sebin, Sujeel.")
_AUDIO_NAME: Final = re.compile(
    r"\.(m4a|mp3|wav|ogg|oga|opus|webm|aac|amr|flac|mpga|mpeg|3gp|caf|wma)$", re.I)
#: A video file counts as a voice note only when its name says so (Teams'
#: own recordings come as .mp4).
_VOICE_WORDS: Final = re.compile(r"voice|audio|recording|record", re.I)


# ── spoken replies ─────────────────────────────────────────────────────

#: A reply spoken in full up to this long; longer, its start and a pointer.
SPOKEN_CHARS: Final = 450
_LINK: Final = re.compile(r"\[([^\]\n]{1,120})\]\((https?://[^\s)]+)\)")
_URL: Final = re.compile(r"https?://\S+")
_EMOJI: Final = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]")


def can_speak(settings: Settings) -> bool:
    return bool(settings.azure_speech_key.strip() and settings.azure_speech_region.strip()) \
        and settings.it_support_voice_replies


def spoken(text: str, *, has_list: bool = False,
           rest: str = "The details are in the message.") -> str:
    """The reply as it's said: links as their words, no addresses, marks or
    emoji; a list or a long answer as its first lines and a pointer to the
    message (a table read out is no use to anyone)."""
    text = _LINK.sub(lambda m: m.group(1), text.replace("[[list]]", ""))
    text = _URL.sub("", _EMOJI.sub("", text)).replace("**", "")
    lines = [ln.strip(" -•*\t") for ln in text.splitlines()]
    text = " ".join(ln for ln in lines if ln)
    text = re.sub(r"\s+", " ", text).strip()
    if has_list or len(text) > SPOKEN_CHARS:
        sentences = re.split(r"(?<=[.!?])\s+", text)
        head = ""
        for sentence in sentences:
            if len(head) + len(sentence) > 220:
                break
            head = f"{head} {sentence}".strip()
        text = f"{head or sentences[0][:200]} {rest}"
    return text


async def speak(http: httpx.AsyncClient, settings: Settings, text: str, *, voice: str = "",
                sound: str = "audio-24khz-48kbitrate-mono-mp3") -> bytes:
    """The text in a natural voice, as an mp3 (Azure Speech)."""
    region = settings.azure_speech_region.strip()
    voice = voice or settings.it_support_voice_reply_voice.strip() or "en-US-AvaMultilingualNeural"
    ssml = (f"<speak version='1.0' xml:lang='en-US'><voice name='{voice}'>"
            f"{html.escape(text)}</voice></speak>")
    response = await http.post(
        f"https://{region}.tts.speech.microsoft.com/cognitiveservices/v1",
        headers={"Ocp-Apim-Subscription-Key": settings.azure_speech_key.strip(),
                 "Content-Type": "application/ssml+xml",
                 "X-Microsoft-OutputFormat": sound,
                 "User-Agent": "it-support"},
        content=ssml.encode("utf-8"), timeout=httpx.Timeout(30.0, connect=10.0))
    if response.status_code != 200:
        raise RuntimeError(f"text-to-speech answered {response.status_code}: "
                           f"{response.text[:200]}")
    return response.content


def is_audio(name: str, content_type: str = "") -> bool:
    """Whether a file sent in the chat is something to listen to."""
    audio_type = content_type.startswith("audio/") or content_type.endswith(".audio")
    if audio_type or _AUDIO_NAME.search(name or ""):
        return True
    return bool(re.search(r"\.mp4$", name or "", re.I) and _VOICE_WORDS.search(name or ""))


#: A recording's format by its first bytes, for the file name Whisper reads
#: the format from (a Teams voice note comes with no name at all).
_FORMATS: Final = ((b"OggS", "ogg"), (b"RIFF", "wav"), (b"fLaC", "flac"), (b"ID3", "mp3"),
                   (bytes([0x1A, 0x45, 0xDF, 0xA3]), "webm"), (b"#!AMR", "amr"))


def named(data: bytes, name: str) -> str:
    """``name`` with the extension its bytes say it is."""
    base = name or "voice-note"
    stem = base.rsplit(".", 1)[0] if _AUDIO_NAME.search(base) else base
    if data[4:8] == b"ftyp":
        return f"{stem}.m4a"
    for magic, ext in _FORMATS:
        if data.startswith(magic):
            return f"{stem}.{ext}"
    if data[:2] in (bytes([0xFF, 0xFB]), bytes([0xFF, 0xF3]), bytes([0xFF, 0xF2])):
        return f"{stem}.mp3"
    return name if _AUDIO_NAME.search(name or "") else f"{stem}.m4a"


def ready(settings: Settings) -> bool:
    return bool(settings.groq_api_key.strip()) and settings.it_support_voice_enabled


async def transcribe(http: httpx.AsyncClient, settings: Settings, data: bytes,
                     name: str) -> str:
    """The words in a voice note. Raises on a refusal, so the chat can say so."""
    if len(data) > MAX_BYTES:
        raise ValueError(f"it's {len(data) // 1_048_576} MB, over the 25 MB I can listen to")
    name = named(data, name)
    response = await http.post(
        URL, headers={"Authorization": f"Bearer {settings.groq_api_key.strip()}"},
        data={"model": settings.it_support_voice_model, "response_format": "json",
              "temperature": "0", "prompt": VOCABULARY,
              **({"language": settings.it_support_voice_language.strip()}
                 if settings.it_support_voice_language.strip() else {})},
        files={"file": (name or "voice.m4a", data)},
        timeout=httpx.Timeout(90.0, connect=10.0),
    )
    if response.status_code != 200:
        raise RuntimeError(f"speech-to-text answered {response.status_code}: "
                           f"{response.text[:200]}")
    return clean(str(response.json().get("text") or ""))


#: What Whisper "hears" in silence or noise (tested 2026-11-19: one second of
#: silence came back as "Thank you for watching."). A note that is only this
#: was not heard.
_NOTHING: Final = re.compile(
    r"^(thank(s| you)( (so|very) much)?( for watching| for listening)?|you|bye|"
    r"please subscribe|subtitles by .*|\.+|…)[.!]*$", re.I)


def clean(text: str) -> str:
    """The words, or "" when it's only what Whisper says over silence."""
    text = " ".join(text.split())
    return "" if _NOTHING.match(text) else text


def as_message(message: dict[str, Any], heard: str) -> dict[str, Any]:
    """The Teams message with what was heard as its words, for the rules,
    the history and the brain."""
    said = html.escape(heard) if heard else "(a voice note I couldn't make out)"
    return {**message, "body": {"contentType": "html",
                                "content": f"<p>🎤 {said}</p>"},
            "attachments": [a for a in message.get("attachments") or []
                            if not is_audio(a.get("name") or "", a.get("contentType") or "")]}

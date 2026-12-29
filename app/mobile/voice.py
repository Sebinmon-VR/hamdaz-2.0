"""Talking with the phone's assistant: what they say heard, its answer said.

The user, 2026-12-29: a realtime voice agent on the assistant's page, "very
human", and not with OpenAI. So three services take turns, each one already
here: Groq's Whisper hears (``itsupport.voice``), the assistant's own brain
thinks (``mobile.assistant``: the same access, the same Yes before a change),
and an Azure HD voice speaks.

* **Said a part at a time.** The first few words are made alone, as soon as the
  answer is there and before the phone asks for them; the phone fetches the next
  part while one plays.
* **A spoken yes changes nothing.** One word heard wrong, or somebody else's,
  is too little for a change: Yes is tapped. A spoken no is taken.
* **Nothing is kept** of the sound, in or out; the words are the conversation's.
"""

from __future__ import annotations

import logging
import re
from typing import Final

import httpx

from app.core.config import Settings
from app.itsupport import voice as speech

logger = logging.getLogger("hamdaz.mobile")

#: A minute of talking is well under 1 MB from a browser, 4 MB as plain sound.
MAX_BYTES: Final = 5 * 1024 * 1024
SOUND: Final = "audio-24khz-96kbitrate-mono-mp3"
#: Used when the HD voice is refused (its region or the plan's limit).
PLAIN_VOICE: Final = "en-US-AvaMultilingualNeural"

#: For the brain, on a turn that is spoken.
ALOUD: Final = """\
They are talking with you: they said this, and your answer is read out to them. Answer as a
colleague would across a desk: one or two short sentences, the answer first, everyday words and
contractions. No lists, brackets, headings or links. More than three things: say how many, name
the two or three that matter most, and stop. Say a tender by what it is, and its number only when
asked. What they said was written down by a machine, so a name or a number may be misheard: go by
the closest thing that exists, and ask when two fit."""

#: Said while it looks, and when something went wrong; made once per process.
LINES: Final[dict[str, str]] = {
    "wait1": "Let me check.",
    "wait2": "One moment.",
    "wait3": "Okay, let me have a look.",
    "wait4": "Sure, just a second.",
    "still": "Still looking, nearly there.",
    "again": "Sorry, I didn't catch that. Could you say it again?",
    "tap": "Just tap Yes on the screen, so I get it right.",
}
_made: dict[tuple[str, str], bytes] = {}

_AMOUNT: Final = re.compile(r"\b(AED|USD|EUR|GBP|INR|SAR)\s?(\d[\d,]*)(?:\.(\d+))?")
_MONEY: Final = {"AED": "dirhams", "USD": "dollars", "EUR": "euros", "GBP": "pounds",
                 "INR": "rupees", "SAR": "riyals"}
_LONG_NUMBER: Final = re.compile(r"(?<![\d,.])\d{6,}(?![\d,]|\.\d)")
_SAID_AS: Final = ((re.compile(r"\bBCD\b"), "closing date"), (re.compile(r"\bRFQs\b"), "R F Qs"),
                   (re.compile(r"\bRFQ\b"), "R F Q"), (re.compile(r"\s*&\s*"), " and "))
#: Where a long first sentence takes a breath.
_BREATH: Final = re.compile(r"^(.{24,90}?[:;,])\s+(.{30,})$")
_SENTENCE: Final = re.compile(r"(?<=[.!?])\s+(?=[\"'“A-Z0-9])")


def ready(settings: Settings) -> bool:
    return speech.ready(settings) and speech.can_speak(settings)


async def hear(http: httpx.AsyncClient, settings: Settings, sound: bytes) -> str:
    return await speech.transcribe(http, settings, sound, "said")


def aloud(text: str) -> str:
    """As a person says it: money by its name, long numbers digit by digit."""
    def money(m: re.Match[str]) -> str:
        cents = m[3] if m[3] and m[3].strip("0") else ""
        return f"{m[2]}{'.' + cents if cents else ''} {_MONEY[m[1]]}"

    text = _LONG_NUMBER.sub(lambda m: " ".join(m[0]), _AMOUNT.sub(money, text))
    for pattern, words in _SAID_AS:
        text = pattern.sub(words, text)
    return text


def parts(text: str, *, listed: bool = False, asks: bool = False) -> list[str]:
    """The answer in the pieces it is said in: its first sentence, then the rest
    in pieces of a breath or two."""
    said = aloud(speech.spoken(text, has_list=listed, rest="The rest is on your screen."))
    out: list[str] = []
    for sentence in _SENTENCE.split(said):
        if len(out) > 1 and len(out[-1]) + len(sentence) < 200 or out and len(out[-1]) < 25:
            out[-1] += " " + sentence
        else:
            out.append(sentence)
    if out and len(out[0]) > 80 and (m := _BREATH.match(out[0])):
        out[0:1] = [m[1], m[2]]
    if asks:
        out.append("Tap Yes if that's right.")
    return [p for p in out if p.strip()]


_WORD: Final = re.compile(r"[a-z0-9']+")


def echo(heard: str, said: str) -> bool:
    """Whether what was heard over its own voice is that voice: nearly every
    word of it was in what it was saying."""
    words, own = _WORD.findall(heard.lower()), set(_WORD.findall(aloud(said).lower()))
    return len(words) > 1 and sum(w in own for w in words) / len(words) >= 0.8


async def say(http: httpx.AsyncClient, settings: Settings, text: str) -> bytes:
    """The words in its voice, as an mp3; in the plain one if the HD is refused."""
    voice = settings.phone_voice.strip() or PLAIN_VOICE
    try:
        return await speech.speak(http, settings, text, voice=voice, sound=SOUND)
    except (RuntimeError, httpx.HTTPError) as exc:
        if voice == PLAIN_VOICE:
            raise
        logger.warning("phone assistant: %s didn't speak: %s", voice, exc)
        return await speech.speak(http, settings, text, voice=PLAIN_VOICE, sound=SOUND)


async def line(http: httpx.AsyncClient, settings: Settings, name: str) -> bytes:
    key = (settings.phone_voice, name)
    if key not in _made:
        _made[key] = await say(http, settings, LINES[name])
    return _made[key]

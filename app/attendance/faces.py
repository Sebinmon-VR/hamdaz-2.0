"""Whose face it is: sign-in and check-in for the phone app.

Asked for on 2026-12-23: "instead of employee id can we do like a face id so no
one can enter the uid of others", using "the photos in the web"; then, as one
photo missed people in poor light, "do like a 3d scan of face".

**A scan is three to six photos** while the head turns from straight to one side.
In each, 478 points are placed on the face. What the points did from
photo to photo gives the face's depth (``depth``), with no depth camera: a real
head has some, a printed photo turned in the hand has none. A video of the
person played on a screen still passes; the README says so.

**What is kept is a face code**, 128 numbers. The photos of a scan are joined
into one code, which finds the person far more often than one photo does. Two
are kept per person: ``code`` from the photo they were set up with (often the
Organisation page's), and ``scan`` from their own phone, once it matched the
first. The photos are read and dropped: nothing here writes one.

It runs on this server, with three small open models: YuNet finds the face
(MIT), MediaPipe's face mesh places the points and SFace makes the code (both
Apache 2.0). No outside service sees anyone's face, and there is no fee.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import numpy as np
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import InvalidTokenError, sign, verify
from app.models.attendance import AttendanceFace, AttendancePerson
from app.models.user import User

_MODELS: Final = Path(__file__).parent / "face_models"

#: How alike two codes must be. Checking in is one face against one person's;
#: signing in is one against everybody's, so it asks for more, and for the
#: next best to be clearly further away.
SAME: Final = 0.40
SIGN_IN: Final = 0.46
CLEAR_BY: Final = 0.08
#: A turned photo is harder to read, and only has to be the same person as the
#: straight one taken seconds before it.
SAME_TURNED: Final = 0.30

#: In degrees. The straight photo, and how far from it the head must turn, to
#: either side. (A flat photo turned 50 reads as 6.)
STRAIGHT: Final = 14.0
TURNED_BY: Final = 15.0
#: How far up or down the phone may be held.
NOD: Final = 28.0
#: The least depth a turning head shows. Measured on 15 people, turning to one
#: side only: 0.09 and up for a head, never above 0.05 for a flat photo.
DEPTH: Final = 0.065

MAX_BYTES: Final = 4_000_000
MIN_PHOTOS: Final = 3
MAX_PHOTOS: Final = 6
#: The face's width in the photo. Smaller ones give a poor code.
MIN_FACE: Final = 70
_LONG_SIDE: Final = 960
#: For a scan, which can be asked to do better: the face's share of the photo's
#: width, how light it is (0 to 255) and how sharp. Only what really stops a
#: match: at light 45 and with some movement it still finds the person.
NEAR: Final = 0.30
DARK: Final = 28
BRIGHT: Final = 238
SHARP: Final = 4.5

CHECK_AUDIENCE: Final = "hamdaz:face-check"
CHECK_MINUTES: Final = 15
TRIES: Final = 3


class FaceError(Exception):
    """A photo that can't be used; the message is for whoever took it."""


@dataclass(frozen=True)
class Look:
    """One photo: where the face is, and which way it points."""

    #: 478 points: across, down, and towards the camera, in the photo's pixels.
    points: np.ndarray
    size: tuple[int, int]
    #: Degrees to one side and up or down. About 0 looking at the camera.
    turn: float
    nod: float
    width: float
    light: float
    sharp: float
    #: None when only the place of the face was asked for.
    code: np.ndarray | None = None


_engine: tuple[Any, Any, Any] | None = None
_lock = threading.Lock()


def _load() -> tuple[Any, Any, Any]:
    global _engine
    if _engine is None:
        import cv2  # here: most of the API never needs it

        _engine = (
            cv2.FaceDetectorYN.create(
                str(_MODELS / "face_detection_yunet_2023mar.onnx"), "", (320, 320), 0.75),
            cv2.dnn.readNetFromTFLite(str(_MODELS / "face_mesh_mediapipe_float16.tflite")),
            cv2.FaceRecognizerSF.create(
                str(_MODELS / "face_recognition_sface_2021dec_int8.onnx"), ""),
        )
    return _engine


def read(photo: bytes, *, code: bool = True) -> Look:
    """The one face in a photo. ``FaceError`` when there isn't just one."""
    import cv2

    if not photo or len(photo) > MAX_BYTES:
        raise FaceError("That photo couldn't be read. Try again.")
    # Upright as it was taken: OpenCV follows the camera's rotation mark.
    image = cv2.imdecode(np.frombuffer(photo, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise FaceError("That photo couldn't be read. Try again.")
    high, wide = image.shape[:2]
    if (scale := _LONG_SIDE / max(high, wide)) < 1:
        image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        high, wide = image.shape[:2]
    with _lock:  # the models keep state between calls
        finder, net, coder = _load()
        finder.setInputSize((wide, high))
        _, found = finder.detect(image)
        if found is None or not len(found):
            raise FaceError("No face was seen. Hold the phone at eye level, in good light.")
        found = sorted(found, key=lambda f: f[2] * f[3], reverse=True)
        face = found[0]
        if len(found) > 1 and found[1][2] * found[1][3] > 0.45 * face[2] * face[3]:
            raise FaceError("Two faces were seen. Only you should be in the picture.")
        if face[2] < MIN_FACE:
            raise FaceError("Your face is too far away. Hold the phone closer.")
        points, crop = _points(cv2, net, image, face)
        made = _code(coder, image, face) if code else None
    turn, nod = _pose(points)
    grey = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)[64:192, 64:192]
    return Look(points=points, size=(wide, high), turn=turn, nod=nod, width=float(face[2]),
                light=float(np.median(grey)), sharp=float(cv2.Laplacian(grey, cv2.CV_32F).std()),
                code=made)


def _points(cv2: Any, net: Any, image: np.ndarray, face: np.ndarray) -> tuple[np.ndarray, Any]:
    """The mesh model looks at the face upright, in a square half as big again."""
    eyes = face[6:8] - face[4:6]
    middle = (float(face[0] + face[2] / 2), float(face[1] + face[3] / 2))
    zoom = 256 / (1.5 * float(max(face[2], face[3])))
    to = cv2.getRotationMatrix2D(middle, float(np.degrees(np.arctan2(eyes[1], eyes[0]))), zoom)
    to[0, 2] += 128 - middle[0]
    to[1, 2] += 128 - middle[1]
    crop = cv2.warpAffine(image, to, (256, 256), borderMode=cv2.BORDER_REPLICATE)
    net.setInput(cv2.dnn.blobFromImage(crop, 1 / 255, swapRB=True))
    raw = np.array(net.forward("Identity"), np.float32).reshape(478, 3)
    back = cv2.invertAffineTransform(to)
    return np.c_[raw[:, :2] @ back[:, :2].T + back[:, 2], raw[:, 2] / zoom], crop


def _pose(points: np.ndarray) -> tuple[float, float]:
    """From cheek to cheek, and from forehead to chin."""
    across, down = points[454] - points[234], points[152] - points[10]
    return (float(np.degrees(np.arctan2(across[2], np.hypot(across[0], across[1])))),
            float(np.degrees(np.arctan2(down[2], np.hypot(down[0], down[1])))))


def _code(coder: Any, image: np.ndarray, face: np.ndarray) -> np.ndarray:
    """With its mirror image, which steadies it."""
    wide = image.shape[1]
    other = face.copy()
    other[0] = wide - face[0] - face[2]
    for to, of in ((4, 6), (6, 4), (8, 8), (10, 12), (12, 10)):  # eyes, nose, mouth
        other[to], other[to + 1] = wide - 1 - face[of], face[of + 1]
    flipped = np.ascontiguousarray(image[:, ::-1])
    return _unit(sum(_unit(np.array(coder.feature(coder.alignCrop(i, f)), np.float32).flatten())
                     for i, f in ((image, face), (flipped, other))))


def _unit(code: np.ndarray) -> np.ndarray:
    return code / max(float(np.linalg.norm(code)), 1e-6)


def alike(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b))


def fault(look: Look) -> str | None:
    """Why a photo isn't good enough for a scan, said while it can be put right."""
    if look.width < NEAR * look.size[0]:
        return "Come a little closer."
    if look.light < DARK:
        return "It's too dark here. Face a window or a lamp."
    if look.light > BRIGHT:
        return "The light is too strong. Turn away from it."
    if abs(look.nod) > NOD:
        return "Hold the phone at eye level."
    if look.sharp < SHARP:
        return "Hold still."
    return None


def depth(looks: list[Look]) -> float:
    """How deep the face is, from how its points moved between the photos.

    Points on something flat, seen from any side, are described by two numbers
    each; on a head it takes a third (Tomasi and Kanade, 1992). This is the
    size of that third one, against the second."""
    seen = [axis - axis.mean() for look in looks for axis in look.points[:468, :2].T]
    parts = np.linalg.svd(np.array(seen), compute_uv=False)
    return float(parts[2] / max(float(parts[1]), 1e-6))


def join(looks: list[Look]) -> np.ndarray:
    """One code for a whole scan, once it is one person and a real head."""
    first = min(looks, key=lambda x: abs(x.turn))
    if abs(first.turn) > STRAIGHT:
        raise FaceError("Look straight at the camera to begin with.")
    if max(abs(x.turn - first.turn) for x in looks) < TURNED_BY:
        raise FaceError("Turn your head to one side.")
    if any(alike(first.code, x.code) < SAME_TURNED for x in looks):
        raise FaceError("The pictures don't match each other. Try again, in good light.")
    if depth(looks) < DEPTH:
        raise FaceError("That looks flat, like a photo. Use your own face.")
    return _unit(sum(x.code for x in looks))


async def scan(photos: list[bytes]) -> np.ndarray:
    if not MIN_PHOTOS <= len(photos) <= MAX_PHOTOS:
        raise FaceError("The scan didn't finish. Try again.")
    return await asyncio.to_thread(lambda: join([read(p) for p in photos]))


async def read_one(photo: bytes, *, code: bool = True) -> Look:
    return await asyncio.to_thread(read, photo, code=code)


_net: list[int] = json.loads((_MODELS / "net.json").read_text())["points"]


def dots(look: Look) -> list[int]:
    """The points the app draws, each across, down and deep, in thousandths of
    the photo's width. The lines between them are the app's (``net.json``)."""
    points = look.points[_net] * (1000 / look.size[0])
    return [round(float(n)) for n in points.flatten()]


# ── kept codes ─────────────────────────────────────────────────────────


def pack(code: np.ndarray) -> bytes:
    return code.astype("<f4").tobytes()


def unpack(raw: bytes) -> np.ndarray:
    return np.frombuffer(raw, "<f4")


def closest(kept: AttendanceFace, code: np.ndarray) -> float:
    return max(alike(unpack(raw), code) for raw in (kept.code, kept.scan) if raw)


def learn(kept: AttendanceFace, code: np.ndarray) -> None:
    """Keep a scan that matched, in place of the one before: the same phone and
    face as next time. Always held against the photo they were set up with, so
    it can't wander off to somebody else."""
    if alike(unpack(kept.code), code) >= SIGN_IN:
        kept.scan, kept.scanned_at = pack(code), datetime.now(UTC)


async def for_person(session: AsyncSession, person_id: uuid.UUID) -> AttendanceFace | None:
    return await session.scalar(
        select(AttendanceFace).where(AttendanceFace.person_id == person_id))


async def _everyone(session: AsyncSession) -> list[AttendanceFace]:
    """Active people only: someone who has left can't be found by their face."""
    rows = await session.scalars(
        select(AttendanceFace)
        .join(AttendancePerson, AttendancePerson.id == AttendanceFace.person_id)
        .outerjoin(User, User.id == AttendancePerson.user_id)
        .where(AttendancePerson.is_active, or_(User.id.is_(None), User.is_active)))
    return list(rows)


async def ranked(session: AsyncSession, code: np.ndarray) -> list[tuple[uuid.UUID, float]]:
    people = [(kept.person_id, closest(kept, code)) for kept in await _everyone(session)]
    return sorted(people, key=lambda p: p[1], reverse=True)


async def find(session: AsyncSession, code: np.ndarray) -> uuid.UUID | None:
    """Whose face it is; None when it is nobody's, or not clearly one person's."""
    best = await ranked(session, code)
    if not best or best[0][1] < SIGN_IN:
        return None
    if len(best) > 1 and best[0][1] - best[1][1] < CLEAR_BY:
        return None
    return best[0][0]


# ── a check, for the check-in that follows it ──────────────────────────


def ticket(person_id: uuid.UUID, matched: bool, secret: str) -> str:
    return sign({"sub": str(person_id), "matched": matched}, secret=secret,
                ttl_minutes=CHECK_MINUTES, audience=CHECK_AUDIENCE)


def asks(kept: AttendanceFace | None, device: str | None) -> bool:
    """Whether a check-in from this phone needs the face. Once it has matched
    there, at sign-in or at a check-in, it doesn't: the user, 2026-12-23, "if
    the user is logined via faceid then no need to do face id for checkin"."""
    return kept is not None and (device is None or kept.phone != device)


def flags(person_id: uuid.UUID, asked: bool, given: str | None, secret: str) -> list[str]:
    """What a check-in carries for the manager: nothing when the face matched.

    One that was checked and didn't match says so even on a phone that needn't
    ask: the app opened there with no signal, and the photos came later."""
    try:
        claims = verify(given, secret=secret, audience=CHECK_AUDIENCE) if given else {}
    except InvalidTokenError:
        claims = {}
    if claims.get("sub") == str(person_id):
        return [] if claims.get("matched") is True else ["face_failed"]
    return ["no_face"] if asked else []


class Tries:
    """Failures by key, over a while. In memory: a restart forgives."""

    def __init__(self, window: float) -> None:
        self._window = window
        self._failed: dict[str, deque[float]] = defaultdict(deque)

    def count(self, key: str) -> int:
        seen = self._failed.get(key)
        if seen is None:
            return 0
        while seen and seen[0] < time.monotonic() - self._window:
            seen.popleft()
        if not seen:
            del self._failed[key]
            return 0
        return len(seen)

    def failed(self, key: str) -> int:
        self._failed[key].append(time.monotonic())
        return self.count(key)

    def clear(self, key: str) -> None:
        self._failed.pop(key, None)


#: One person's check-in: three, then it is kept and flagged.
person_tries = Tries(window=900)
#: Sign-in, by phone and by address. An office shares one address, so that
#: allowance is wide; the phone's is what a guesser meets.
phone_tries = Tries(window=600)
address_tries = Tries(window=600)
PHONE_ALLOWED: Final = 8
ADDRESS_ALLOWED: Final = 60
#: Photos looked at while scanning, which say nothing about who it is.
looks = Tries(window=600)
LOOKS_ALLOWED: Final = 400
LOOKS_ADDRESS: Final = 4000

"""Microsoft Neural TTS voice synthesis for shota-persona QQ voice replies."""
import asyncio
import json
import re
import uuid
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CACHE_DIR = BASE_DIR / "logs" / "tts_cache"
DEFAULT_EDGE_VOICE = "zh-CN-YunxiaNeural"  # Microsoft Neural Chinese young-boy (shota) voice
DEFAULT_EDGE_RATE = "+14%"
DEFAULT_EDGE_PITCH = "+4Hz"
MAX_TEXT_LEN = 300


def _cleanup_cache(max_age_sec: int = 1800) -> None:
    if not CACHE_DIR.exists():
        return
    now = time.time()
    for p in CACHE_DIR.glob("tts_*.mp3"):
        try:
            if p.is_file() and now - p.stat().st_mtime > max_age_sec:
                p.unlink(missing_ok=True)
        except OSError:
            pass


def _clean_text(text: str) -> str:
    cleaned = " ".join((text or "").strip().split())
    return cleaned[:MAX_TEXT_LEN]


_PROFILES = {
    "normal": (DEFAULT_EDGE_RATE, DEFAULT_EDGE_PITCH, "+0%"),
    "heated": ("+23%", "+9Hz", "+6%"),
    "joy": ("+21%", "+13Hz", "+4%"),
    "surprise": ("+12%", "+16Hz", "+3%"),
    "soft": ("+2%", "-2Hz", "-6%"),
}
_CUES = {
    "soft": r"take your time|here for you|sending hugs|sorry for your loss",
    "heated": r"i'm mad|i'm furious|enough already|cut it out",
    "joy": r"we did it|so excited|hooray|hahaha",
    "surprise": r"no way[!?]|oh wow|what[!?]{2}",
}
_QUIET = r"text only|no voice|no audio|don't speak"
_DELIVERIES = {}
try:
    from gmn_autonomy import voice as policy
except ImportError:
    policy = None


def emotion(text):
    if policy:
        return policy.emotion(text, _CUES)
    for mood, pattern in _CUES.items():
        if re.search(pattern, text, re.I):
            return mood
    return "normal"


def reserve_voice(kind, target, text, request="", *, outreach=False, mood=None):
    if policy:
        return policy.reserve(_DELIVERIES, kind, target, text, request=request,
                              outreach=outreach, cues=_CUES, quiet=_QUIET, **({"mood": mood} if mood else {}))
    if (not target or kind not in ("private", "group") or not 2 <= len(text) <= (120 if outreach else 90)
            or re.search(r"https?[:/]|www\.|[<>@#\[\]`]|\d{6,}", text, re.I)
            or re.search(_QUIET, request or "", re.I)
            or (not outreach and emotion(text) not in ("heated", "joy", "surprise"))):
        return False
    now = time.monotonic()
    key = (kind, target)
    for old in list(_DELIVERIES):
        if _DELIVERIES[old] <= now:
            del _DELIVERIES[old]
    if key in _DELIVERIES:
        return False
    _DELIVERIES[key] = now + (180 if kind == "group" else 60)
    return True


def requested_voice(request):
    text = (request or "").strip()
    return bool(not re.search(_QUIET, text, re.I) and re.match(
        r"^(?:(?:please )?(?:reply by voice|send (?:me )?a voice message|answer by voice)\b)", text, re.I))


async def emotional_reply(ws, kind, target, reply, request, *, mood=None, valid=None, explicit=False, journal=None, delivery_token=None, event=None):
    """Return None for text fallback, or a receipt list after a voice attempt."""
    from tool_recovery import (
        DeliveryState,
        ExecutionContext,
        IdempotentDeliveryGuard,
        build_delivery_token,
    )
    text = " ".join(reply.replace("[SPLIT]", " ").split())
    ctx = ExecutionContext(user_goal=text, original_tool="speak", original_args={"text": text}, chat_scope=(kind, target, target))
    guard = IdempotentDeliveryGuard(ctx, journal=journal)
    token = delivery_token or build_delivery_token(
        "emotional_voice", kind=kind, target=target, event=event, text=text, fallback_id=ctx.task_id
    )
    prior_state = guard.state_of(token)
    if prior_state == DeliveryState.CONFIRMED:
        res = await guard.send_once(token, send_record, ws, kind, target, None)
        return [res.receipt] if res.receipt is not None else []
    if prior_state == DeliveryState.UNKNOWN:
        print("[TTS delivery uncertain (journal)]:", kind)
        return []
    if not reserve_voice(kind, target, text, request, mood=mood, outreach=explicit):
        return None
    try:
        path, _ = await asyncio.wait_for(synthesize_voice(text, mood=mood) if mood else synthesize_voice(text), timeout=15)
        if not path:
            print("[TTS unavailable]: empty synthesis result", kind, mood or emotion(text))
            return None
    except Exception as exc:
        print("[TTS unavailable]:", type(exc).__name__, kind, mood or emotion(text))
        return None
    try:
        if valid and not valid():
            return []
        res = await guard.send_once(token, send_record, ws, kind, target, path)
        if res.confirmed:
            print("[TTS sent]:", kind, mood or emotion(text))
            return [res.receipt]
        if res.state == DeliveryState.FAILED:
            # Explicit failure or rejected receipt: safe to fall back to ordinary text.
            print("[TTS send rejected]:", res.detail, kind)
            return None
        # UNKNOWN state (timeout / async / ack without message_id / disconnect): do not duplicate with a text fallback.
        print("[TTS delivery uncertain]:", res.detail, kind)
        return []
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


async def _synthesize_edge(text: str, out_path: Path, *, mood=None) -> bool:
    try:
        import edge_tts
    except ImportError:
        return False
    try:
        rate, pitch, volume = policy.prosody(mood or emotion(text)) if policy else _PROFILES[emotion(text)]
        communicate = edge_tts.Communicate(
            text,
            voice=DEFAULT_EDGE_VOICE,
            rate=rate,
            pitch=pitch,
            volume=volume,
        )
        await asyncio.wait_for(communicate.save(str(out_path)), timeout=20)
        return out_path.is_file() and out_path.stat().st_size > 256
    except Exception as exc:
        print("[Edge TTS error]:", type(exc).__name__)
        return False


async def synthesize_voice(text: str, *, mood=None) -> tuple[Path | None, str]:
    """Synthesize text into a local MP3 file via Microsoft Neural TTS. Returns (path, engine_name)."""
    cleaned = _clean_text(text)
    if not cleaned:
        return None, "empty"
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_cache()
    mp3_path = CACHE_DIR / f"tts_{uuid.uuid4().hex}.mp3"
    ready = False
    try:
        ready = await _synthesize_edge(cleaned, mp3_path, **({"mood": mood} if mood else {}))
        if ready:
            return mp3_path, f"edge:{DEFAULT_EDGE_VOICE}"
        return None, "failed"
    finally:
        if not ready:
            mp3_path.unlink(missing_ok=True)


async def send_record(ws, kind, target, path):
    """Send one native voice segment and preserve the OneBot delivery receipt."""
    if kind not in ('private', 'group') or not target:
        raise ValueError('Missing voice destination')
    segment = {'type': 'record', 'data': {'file': path.resolve().as_uri()}}
    recipient = 'user_id' if kind == 'private' else 'group_id'
    return await ws.send(json.dumps({'action': f'send_{kind}_msg',
        'params': {recipient: target, 'message': [segment]}}))


def to_cq_record(audio_path: Path) -> str:
    uri = audio_path.resolve().as_uri()
    return f"[CQ:record,file={uri}]"

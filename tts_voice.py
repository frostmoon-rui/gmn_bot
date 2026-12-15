"""Microsoft Neural TTS voice synthesis for shota-persona QQ voice replies."""
import asyncio
import json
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


async def _synthesize_edge(text: str, out_path: Path) -> bool:
    try:
        import edge_tts
    except ImportError:
        return False
    try:
        communicate = edge_tts.Communicate(
            text,
            voice=DEFAULT_EDGE_VOICE,
            rate=DEFAULT_EDGE_RATE,
            pitch=DEFAULT_EDGE_PITCH,
        )
        await asyncio.wait_for(communicate.save(str(out_path)), timeout=20)
        return out_path.is_file() and out_path.stat().st_size > 256
    except Exception:
        return False


async def synthesize_voice(text: str) -> tuple[Path | None, str]:
    """Synthesize text into a local MP3 file via Microsoft Neural TTS. Returns (path, engine_name)."""
    cleaned = _clean_text(text)
    if not cleaned:
        return None, "empty"
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_cache()
    mp3_path = CACHE_DIR / f"tts_{uuid.uuid4().hex}.mp3"
    ready = False
    try:
        ready = await _synthesize_edge(cleaned, mp3_path)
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

"""Windows / Microsoft Neural TTS voice synthesis for shota-persona QQ voice replies."""
import asyncio
import hashlib
import os
import subprocess
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CACHE_DIR = BASE_DIR / "logs" / "tts_cache"
DEFAULT_EDGE_VOICE = "zh-CN-YunxiaNeural"  # Microsoft Neural Chinese young-boy (shota) voice
DEFAULT_EDGE_RATE = "+4%"
DEFAULT_EDGE_PITCH = "+4Hz"
MAX_TEXT_LEN = 300


def _cleanup_cache(max_age_sec: int = 1800) -> None:
    if not CACHE_DIR.exists():
        return
    now = time.time()
    for p in CACHE_DIR.iterdir():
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


def _synthesize_windows_sapi(text: str, out_path: Path) -> bool:
    safe_text = text.replace("'", "''")
    safe_out = str(out_path).replace("'", "''")
    ps = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$v = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -eq 'zh-CN' } | Select-Object -First 1; "
        "if ($v) { $s.SelectVoice($v.VoiceInfo.Name) }; "
        "$s.Rate = 1; "
        f"$s.SetOutputToWaveFile('{safe_out}'); "
        f"$s.Speak('{safe_text}'); "
        "$s.Dispose()"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            timeout=20,
            check=False,
        )
        return res.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 256
    except Exception:
        return False


async def synthesize_voice(text: str) -> tuple[Path | None, str]:
    """Synthesize text into a local audio file. Returns (path, engine_name)."""
    cleaned = _clean_text(text)
    if not cleaned:
        return None, "empty"
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_cache()
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]
    stamp = int(time.time())

    mp3_path = CACHE_DIR / f"tts_{stamp}_{digest}.mp3"
    if await _synthesize_edge(cleaned, mp3_path):
        return mp3_path, f"edge:{DEFAULT_EDGE_VOICE}"

    wav_path = CACHE_DIR / f"tts_{stamp}_{digest}.wav"
    ok = await asyncio.to_thread(_synthesize_windows_sapi, cleaned, wav_path)
    if ok:
        return wav_path, "windows:sapi5"
    return None, "failed"


def to_cq_record(audio_path: Path) -> str:
    uri = audio_path.resolve().as_uri()
    return f"[CQ:record,file={uri}]"

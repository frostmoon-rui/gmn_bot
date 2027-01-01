"""Bounded, opt-in Gemini media and advisory decisions."""
import asyncio
import base64
import json
import math
import re
import tempfile
import urllib.request
import urllib.error
from pathlib import Path

from local_settings import setting
from paid_gemini import HourlyBudgetExhausted, reserve_paid_call, meter_key

DECISION = 'gemini-decision-2'
VOICE = 'gemini-transcribe-1'
SPEAK = 'edge-speech'
VIDEO = 'gemini-omni-1.2-flash'
_busy = set()
_slots = asyncio.Semaphore(2)


def request_json(endpoint, body, key, timeout):
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None
    req = urllib.request.Request('https://generativelanguage.googleapis.com/v1beta/' + endpoint,
        json.dumps(body).encode(), {'Content-Type':'application/json', 'x-goog-api-key':key})
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=timeout) as response:
        raw = response.read(48_000_001)
        if len(raw) > 48_000_000:
            raise ValueError('Oversized response')
        return json.loads(raw)


async def invoke(body, cost, timeout):
    key = setting('GEMINI_RESEARCH_PAID_API_KEY', '').strip()
    limit = min(1000, int(setting('GEMINI_PAID_DAILY_POINTS', 0)))
    if not key or not limit or int(setting('GEMINI_PAID_DAILY_CALL_LIMIT', 4)) <= 0:
        raise RuntimeError('Disabled')
    meter = meter_key("decision" if body["model"] == DECISION else
                      "transcribe" if body["model"] == VOICE else "video", body["model"])
    if not await asyncio.to_thread(reserve_paid_call, Path(__file__).with_name('paid_gemini_usage.sqlite3'),
                                   limit, cost=cost, protect=True, meter=meter, day=meter[0][:10]):
        raise BudgetError()
    endpoint = 'decisions' if body['model'] == DECISION else 'interactions'
    return await asyncio.to_thread(request_json, endpoint, body, key, timeout)


class BudgetError(Exception):
    pass


async def decision_request(body, *, free_only=False):
    free = setting("GEMINI_API_KEY", "").strip()
    paid = setting("GEMINI_RESEARCH_PAID_API_KEY", "").strip()
    if free and free != paid:
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(request_json, "decisions", body, free, 4), 4.2)
        except urllib.error.HTTPError as exc:
            if exc.code not in (401, 403, 429, 500, 502, 503, 504):
                raise
        except (TimeoutError, urllib.error.URLError, ConnectionError):
            pass
    if free_only:
        raise ConnectionError("Free Decision unavailable")
    return await asyncio.wait_for(invoke(body, 0.15, 4), 4.5)


async def assess(text, *, review=False, criteria=None):
    if not text or re.search(r'\[CQ:|https?://|\d{7,}|password|secret|api.key|private.only', text, re.I):
        return None
    questions = criteria or ({
        'miss': 'Did the assistant repeat a tool result, miss a correction or fail a concrete request?',
        'deep': 'Does this contain repeated misunderstandings that warrant deeper reflection?',
    } if review else {
        'welcome': 'Does the group message invite others to participate, ask an open question, or offer a clear playful opening for a short reply? Exclude mere statements.',
        'quiet': 'Is someone asking for silence, arguing, talking to someone else or repeating a chain?',
    })
    try:
        data = await decision_request(dict(model=DECISION, input=text[-1500:],
            questions={k:dict(type='noul', instructions=v) for k,v in questions.items()}), **({"free_only": True} if criteria else {}))
        scores = {k: data['answers'][k]['noul'] for k in questions}
        if all(type(v) in (float, int) and 0 <= v <= 1 for v in scores.values()):
            return scores
    except Exception as exc:
        print('[Decision unavailable]', type(exc).__name__)
    return None


async def allow_chime(text):
    scores = await assess(text)
    allowed = scores is not None and (scores['quiet'] < .55 and scores['welcome'] >= .45)
    if scores is not None:
        print(f"[Decision chime]: welcome={scores['welcome']:.2f} quiet={scores['quiet']:.2f} -> {'allow' if allowed else 'skip'}")
    return allowed


async def review_hint(payload):
    try:
        data = json.loads(payload)
        turns = data.get('turns', [])
        if data.get('kind') != 'group' or len(turns) < 2:
            return '', False
        scores = await assess(json.dumps(turns[-3:], ensure_ascii=False), review=True)
        if scores and scores['miss'] >= .78:
            return (' Check for missed requests or duplicate tool actions. Only record a supported '
                    'improvement using the existing topic catalog.', scores['deep'] >= .90)
    except Exception:
        pass
    return '', False


def parse(text):
    speech = re.fullmatch(r'/?(?:read aloud|tts)[:\s]+(.{1,120})', text.strip(), re.I | re.S)
    if speech and speech[1].strip():
        return SPEAK, speech[1].strip(), 0
    if re.fullmatch(r'/?(?:transcribe|speech to text|transcribe this)', text.strip(), re.I):
        return VOICE, '', 0
    m = re.fullmatch(r'/?(?:generate video|make video)\s*(?:([0-9]{1,2})\s*(?:s))?[:\s]+(.{1,1200})', text.strip(), re.I | re.S)
    return (VIDEO, m[2].strip(), int(m[1] or 3)) if m else None


def parts(response, kind):
    for step in response.get('steps', []):
        if step.get('type') == 'model_output':
            for item in step.get('content', []):
                if item.get('type') == kind:
                    yield item


async def make_video(prompt, seconds, picture=None):
    if not 3 <= seconds <= 6 or not prompt:
        raise ValueError('Duration or prompt')
    content = prompt
    if picture:
        blob, mime = picture
        if mime not in ('image/jpeg','image/png','image/webp') or not blob or len(blob)>6_000_000:
            raise ValueError('Unsupported image')
        content = [dict(type='image', mime_type=mime, data=base64.b64encode(blob).decode()),
                   dict(type='text', text=prompt)]
    result = await invoke(dict(model=VIDEO, input=content, store=False,
        response_format=dict(type='video', resolution='360p', duration=f'{seconds}s')), seconds*16, 240)
    for part in parts(result, 'video'):
        if part.get('mime_type') == 'video/mp4':
            video = base64.b64decode(part['data'], validate=True)
            if video[4:8] == b'ftyp':
                return video
    raise ValueError('No MP4')


async def transcribe(audio, duration):
    if not 0 < duration <= 600 or not audio or len(audio)>18_000_000:
        raise ValueError('Unsupported recording')
    data = await invoke(dict(model=VOICE, store=False, input=[dict(type='audio',
        mime_type='audio/mp3', data=base64.b64encode(audio).decode())]), math.ceil(250 * duration / 60) / 100, 120)
    text = '\n'.join(p['text'] for p in parts(data,'text')).strip()
    if not text:
        raise ValueError('No transcript')
    return text


async def run(bot, ws, event, job, raw, messages):
    from media_separation import media_source, fetch_napcat_media, normalize_audio, encode_mp3
    kind, user, group = event['message_type'],event['user_id'],event.get('group_id',0)
    async def send(text):
        return await bot.extensions.send(ws,kind,group,user,text)
    async def call(action, params, timeout=60):
        return await ws.send(json.dumps(dict(action=action,params=params)),receipt_timeout=timeout)
    if user in _busy or _slots.locked():
        return await send(messages['busy'])
    _busy.add(user)
    try:
        async with _slots:
            model, prompt, seconds = job
            original = event
            match = re.search(r'\[CQ:reply,id=(-?\d+)', raw)
            rid = (event.get('reply') or {}).get('message_id') or (match and match[1])
            if rid and model != SPEAK:
                original = await call('get_msg', dict(message_id=int(rid)), 12)
                if not bot.reply_belongs_to(original,event):
                    raise ValueError('Wrong conversation')
            with tempfile.TemporaryDirectory(prefix='gmn-media-', ignore_cleanup_errors=True) as folder:
                root = Path(folder)
                if model == SPEAK:
                    from tool_recovery import (
                        DeliveryState,
                        ExecutionContext,
                        IdempotentDeliveryGuard,
                        build_delivery_token,
                    )
                    from tts_voice import synthesize_voice, send_record
                    target_id = group if kind == 'group' else user
                    journal = getattr(getattr(bot, 'extensions', None), 'delivery_journal', None)
                    ctx = ExecutionContext(user_goal=prompt, original_tool='speak', original_args={'text': prompt}, chat_scope=(kind, group, user))
                    guard = IdempotentDeliveryGuard(ctx, journal=journal)
                    delivery_key = build_delivery_token(
                        "special_speak", kind=kind, target=target_id, event=event, text=prompt, fallback_id=ctx.task_id
                    )
                    prior_state = guard.state_of(delivery_key)
                    if prior_state == DeliveryState.CONFIRMED:
                        res = await guard.send_once(delivery_key, send_record, ws, kind, target_id, None)
                        return res.receipt
                    if prior_state == DeliveryState.UNKNOWN:
                        return None
                    clip, _ = await synthesize_voice(prompt)
                    if not clip:
                        res = await guard.send_once(delivery_key, send, prompt)
                        return res.receipt if res.confirmed else None
                    try:
                        res = await guard.send_once(delivery_key, send_record, ws, kind, target_id, clip)
                    finally:
                        try:
                            clip.unlink(missing_ok=True)
                        except OSError:
                            pass
                    if res.confirmed:
                        return res.receipt
                    if res.state == DeliveryState.FAILED:
                        fb = await guard.send_once(delivery_key, send, prompt)
                        return fb.receipt if fb.confirmed else None
                    # UNKNOWN delivery state (timeout / async / ack-without-message_id / disconnect): do not duplicate!
                    return None
                if model == VOICE:
                    source = media_source(original, '')
                    if not source or source[0] not in ('record','voice','video','file'):
                        return await send(messages['usage'])
                    path = root/'input.media'
                    await fetch_napcat_media(call,original,source,path)
                    engine = bot.media_separation
                    wav, duration = await asyncio.to_thread(normalize_audio,engine.ffmpeg,path,root,engine.silk_module)
                    if duration > 600:
                        return await send(messages['usage'])
                    mp3 = await asyncio.to_thread(encode_mp3,engine.ffmpeg,wav,root/'voice.mp3')
                    from role_bindings import capability
                    listen = capability(bot, "transcribe", transcribe)
                    text = await listen(await asyncio.to_thread(mp3.read_bytes), duration)
                    for i in range(0,len(text),1400):
                        await send(text[i:i+1400])
                else:
                    images = bot.extract_image_segments(original.get('raw_message') or bot.message_text(original))
                    picture = None
                    if images:
                        from media_separation import download_media
                        path = root/'ref.image'
                        await asyncio.to_thread(download_media, images[0]['url'], path)
                        blob = await asyncio.to_thread(path.read_bytes)
                        picture = blob, bot.image_mime(blob)
                    elif rid:
                        return await send(messages['usage'])
                    video = await make_video(prompt,seconds,picture)
                    path = root/'output.mp4'
                    await asyncio.to_thread(path.write_bytes,video)
                    target = {'group_id':group} if kind=='group' else {'user_id':user}
                    await call('send_'+kind+'_msg',dict(**target,message=[
                        dict(type='video',data=dict(file=path.as_uri()))]),120)
    except (BudgetError, HourlyBudgetExhausted):
        await send(messages['budget'])
    except Exception as exc:
        print('[Gemini media]',type(exc).__name__, getattr(exc,'code',None))
        await send(messages['failed'])
    finally:
        _busy.discard(user)

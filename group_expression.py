"""Optional free-tier scoring for short, public conversational turns."""
import json
import re
import time

_TONE = {
    "heated": "Is this animated playful indignation or mock protest?",
    "joy": "Does this express infectious excitement or delight?",
    "surprise": "Is this a strong spontaneous reaction of surprise?",
    "spoken": "Would hearing this short reaction performed aloud clearly improve it?",
    "avoid": "Is this serious, hostile, sensitive, informational or better read silently?",
}
_THREAD = {
    "same": "Is the new line a continuation that still welcomes the drafted reply?",
    "stop": "Is there a correction, stop request, private matter, conflict or topic change?",
}
_engine = None


def shareable(*lines):
    from gmn_autonomy.social import plain
    from gmn_autonomy.v3 import PRIVATE_FLAG
    return all(plain(line, 160) and not PRIVATE_FLAG.search(line) for line in lines)


async def tone(event, learner, plan, reply, request, passive):
    global _engine
    try:
        from gmn_autonomy.voice import Expression, suitable
        from gemini_special import assess
        from tts_voice import _QUIET, _DELIVERIES, emotion
        group = str(event["group_id"])
        if (not shareable(reply, request) or not suitable(reply, 90) or re.search(_QUIET, request, re.I)
                or _DELIVERIES.get(("group", group), 0) > time.monotonic()):
            return None
        level = learner.attention.resistance(event) if learner else 0
        if level >= 2:
            return None
        from tts_voice import requested_voice
        if requested_voice(request):
            return None if passive else "requested"
        scores = await assess(reply, criteria=_TONE)
        if not scores:
            return None if level else emotion(reply)
        if _engine is None:
            _engine = Expression()
        chosen = _engine.choose((group, str(event["user_id"])), scores, passive=passive,
                                warmth=plan.warmth, resistance=level)
        # A short expressive reply may be worth speaking without two very high scores.
        if (not chosen and not level and scores["avoid"] < .30 and len(reply) <= 48
                and scores["spoken"] >= (.60 if passive else .53)):
            strongest = max(("heated", "joy", "surprise"), key=scores.get)
            if scores[strongest] >= .55 or (scores[strongest] >= .40 and emotion(reply) == strongest):
                chosen = strongest
        print("[Group voice mood]:", chosen or "text", "passive=", passive)
        return chosen
    except Exception as exc:
        print("[Group voice check error]:", type(exc).__name__)
        return None


async def refresh(features, event, learner, original, draft):
    """Only revalidate one recent undirected continuation by the same speaker."""
    try:
        from gemini_special import assess
        key = str(event["group_id"])
        generation = features.room_generation[key]
        candidate = dict(event, _room_generation=generation)
        if generation != event["_room_generation"] + 1 or not features.can_interject(candidate, learner):
            return
        line, actor, repeat, at = features.repeat_arrivals[key]
        if (repeat or actor != event["user_id"] or line == original or time.monotonic() - at > 12
                or max(map(len, (line, original, draft))) > 160 or "@" in line
                or not shareable(line, original, draft)):
            return
        scores = await assess(json.dumps([original, line, draft], ensure_ascii=False), criteria=_THREAD)
        if (scores and scores["same"] >= .85 and scores["stop"] < .2
                and features.can_interject(candidate, learner)):
            event["_room_generation"] = generation
    except Exception:
        return

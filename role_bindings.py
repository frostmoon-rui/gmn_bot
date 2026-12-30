"""Bind the optional cognitive runtime to the host's existing providers."""
import json


async def decide(instruction, payload):
    from gemini_special import allow_chime, assess
    from gmn_autonomy.social import PASSIVE_DECISION
    from gmn_autonomy.v3 import OUTREACH_GATE

    if instruction == PASSIVE_DECISION:
        return json.dumps({"interject": await allow_chime(payload) is True})
    if instruction != OUTREACH_GATE:
        return None
    data = json.loads(payload)
    if data.get("surface") not in ("private", "group") or not data.get("topic"):
        return '{"send":false}'
    summary = {key: data[key] for key in ("surface", "topic", "reason")}
    scores = await assess(json.dumps(summary), criteria={
        "welcome": "Given an already permitted contact, is this a timely, meaningful reason for a brief check-in or topical group opening?",
        "intrusive": "Would raising this topic be intrusive, sensitive or pressure someone to reply?",
    })
    if not scores:
        return None
    return json.dumps({"send": scores["welcome"] >= .65 and scores["intrusive"] < .25})


def bindings(review, draw):
    from gemini_special import transcribe
    from tts_voice import synthesize_voice
    return dict(decision_caller=decide, neon_caller=review, transcribe_caller=transcribe,
                image_caller=draw, tts_caller=synthesize_voice)


def capability(bot, key, fallback):
    bridge = getattr(bot, "autonomy_bridge", None)
    runtime = getattr(getattr(bridge, "adapter", None), "runtime", None)
    providers = getattr(runtime, "capabilities", None)
    provider = providers.get(key) if isinstance(providers, dict) else None
    return provider if callable(provider) else fallback

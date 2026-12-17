"""Recognize a city sent as a direct reply to the bot's binding prompt."""
import re
from bot_features import mention_targets
from unicodedata import normalize


def city_from_binding_reply(text, quote, actor, bot, kind, prompts):
    if not quote or bot is None or str(quote.get('user_id')) != str(bot):
        return ''
    raw = quote.get('raw_message', '')
    if not isinstance(raw, str) or not any(prompt in raw for prompt in prompts):
        return ''
    if kind == 'group' and str(actor) not in mention_targets(raw):
        return ''
    value = normalize('NFKC', text).strip().rstrip('。.!！?？').strip()
    if not 2 <= len(value) <= 80:
        return ''
    if not all(c.isalpha() or c in " ,，-'·*|" for c in value):
        return ''
    return value


def cache_prompt(cache, receipt, kind, group, actor, bot, prompt):
    from attention_learning import message_id
    ident = message_id(receipt)
    if not ident:
        return
    prefix = f"[CQ:at,qq={actor}]" if kind == "group" else ""
    cache[int(ident)] = dict(user_id=bot, nickname="Bot", message_type=kind,
        group_id=group, peer_user_id=actor, binding_actor=str(actor),
        text=prompt, raw_message=prefix + prompt)
    if len(cache) > 1500:
        for key in list(cache)[:300]:
            cache.pop(key, None)


def cached_prompt(cache, raw, event, actor, bot):
    from bot_features import reply_belongs_to
    match = re.search(r"\[CQ:reply,id=(-?\d+)(?:,[^\]]*)?\]", raw)
    if match:
        quote = cache.get(int(match[1]))
        if (quote and quote.get("binding_actor") == str(actor)
                and str(quote.get("user_id")) == str(bot) and reply_belongs_to(quote, event)):
            return quote
    return None

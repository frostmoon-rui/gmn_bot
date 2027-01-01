import random
"""On-demand tools, low-interruption preferences and opt-in reminders; no live bot import."""
import asyncio
import base64
import html
import json
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from bot_care import crisis_intent

TZ = timezone(timedelta(hours=8))
HELP = {'celestial-weather': 'Celestial weather: Sun weather | Moon weather | Mars weather | Titan weather | celestial weather:M78 | celestial weather:Land of Light. Real astronomical objects, fictional settings and ambiguous names are labeled separately. Missing facts remain unknown. Reference Sun/Moon profiles remain available when live research fails. Cards retain sources and observation epochs.',
        'local-weather': 'Local high-resolution weather charts\n'
                    '/24h temperature Paris | /current temperature Paris | /current precipitation Paris\n'
                    '/24h precipitation Paris | /30d precipitation Paris\n'
                    '/temperature forecast Paris | /precipitation forecast Paris\n'
                    'Use /local current temperature without a city to read your own saved area.\n'
                    'Bare original commands still return national maps. Saved records are not overwritten.\n'
                    '1920-pixel-wide panels label every real hourly sample. Forecasts are dashed; missing points stay missing.\n'
                    'Past 30-day totals exclude today; current rain interval and hourly totals are kept separate.\n'
                    'Open-Meteo historical model estimates are not station observations. No artificial minute-level interpolation.\n'
                    'Regular multi-source weather cards and cat briefings remain available.',
        'weather': 'Weather queries (all existing features remain available)\n'
                   'weather Paris | Paris weather | weather Siming District*Xiamen\n'
                   'child*parent selects an explicit district/city hierarchy without replacing saved locations.\n'
                   'weather today | weather tomorrow | set location:city\n'
                   'The full card, cat briefing, comparisons and opt-in 22:30 notifications remain available.\n'
                   'National products: help weather-maps',
        'weather-maps': 'National weather maps (mention me in groups; / is optional)\n'
                        '/24h temperature: daily mean temperature observations\n'
                        '/current temperature: latest published hourly temperature observations\n'
                        '/current precipitation: one-hour precipitation observations\n'
                        '/24h precipitation: observed 24-hour precipitation total\n'
                        '/30d precipitation: past-30-day total, not a 30-day forecast\n'
                        '/china precipitation forecast: next-24-hour precipitation forecast\n'
                        '/china temperature forecast: next-24-hour maximum temperature forecast\n'
                        'Original NMC legends and source marks are retained. Charts are national, not city-specific.\n'
                        'Demand-only downloads, shared five-minute cache, short failure backoff; never saved as stickers.',
        'website': 'Website interaction (mention me in groups; send directly in private)\n'
            'https://frostmoonrui.com\n'
            'website screenshot:home / about / friends / resources / food / projects\n'
            'Example: website screenshot:friends ja light\n'
            'Languages: zh / en / ru / ja. Themes: dark / light. Defaults: en dark.\n'
            'recommended links / friend application open the matching page screenshot and link.\n'
            'Submit applications yourself on the website; approval is required before publication.\n'
            'Live, on-demand captures reply only to this chat and never enter the sticker library.\n'
            'One request per user every 30 seconds. Optional browser support must be installed.\n'
            'Fixed public pages only; no studio, unlisted room, automatic edits or publication.',
        'general': '🐾 Lucky Cat · Quick guide\n'
            'Mention me in groups; speak directly in private. Use cat help to open this guide.\n'
            'A background job sends one progress notice after 30 seconds if still running.\n'
            'Chat: ask a question | generate image:description\n'
            'Video: reply to a card and mention me with summarize video, or summarize video:URL\n'
            'Cards: reply and mention me with view card, play music, summarize video, or weather forecast.\n'
            'Audio: /play music SONG - ARTIST | /download audio URL | separate audio (help video)\n'
            'Sticker correction: reply to my image and mention me with delete; retract and image-blocklist it.\n'
            'Weather: set location:city | weather today | weather tomorrow (complete weather image + Gemini briefing)\n'
            'Natural requests can invoke weather, deep research, maps, screenshots and other output tools; existing permissions still apply.\n'
            'Website: website screenshot:home | recommended links | friend application (help website)\n'
            'Care: comfort me | keep me company | grounding exercise | mental health support | '
            'first aid:situation\n'
            'Tools: remind me 10 minutes rest | my reminders | cancel reminder ID\n'
            'Preferences: call me Rain | do not disturb on/off | clear context\n'
            'More: help search / video / maps / food map / website / identity / admin | bot status',
 'video': '🎬 Video information summary\n'
          'Reply to a shared card and mention me with summarize video, or use summarize video:URL. '
          'Reply to audio, video or a QQ voice message with separate audio. Add voice for short playback copies.\nUse /play music SONG - ARTIST. A unique QQ Music match is tried first when configured. VIP previews show their duration. The bot sends an MP3 and one voice preview up to 60 seconds. Use /get track 1 to repeat an automatic match within 10 minutes. For same-title tracks, mention the bot with the artist within 10 minutes, or use /get track 1. Add file for MP3. /kugou music and /netease music open official search pages.\n'
          'Use /download audio URL to get a full MP3 and complete QQ voice playback in parts up to two minutes from a public file, an embedded audio or video player, a podcast feed or an unencrypted HLS recording. Limit: 80 MiB and 10 minutes. Reply to a QQ video or audio attachment with /download audio to extract its audio.\n'
          'You can also ask about your most recent card from the last 30 minutes.\n'
          'Public information is fetched in the background; MiMo 2.6 Flash returns 2–3 sentences '
          'within 3 minutes. Use view sources to check references.\n'
          'This summarizes public metadata rather than watching the audiovisual content. Bilibili '
          'gets detailed metadata where available; other sites depend on readable public pages. '
          'Native QQ video usually needs the original public page URL. Sharing alone does not '
          'trigger a reply.',
 'search': '🔎 Search (allowlisted users)\n'
           'search:question → Python retrieval + MiMo 2.6 Flash summary\n'
           'ask assistant:question → Gemini planning + Python retrieval + MiMo 2.6 Pro synthesis\n'
           'gemini4neon answer:question → Neon only; mention me in groups\n'
           'use gemini4neon:question → Neon answer; mention me in groups\n'
           'The conversation model decides when ordinary questions need current evidence or an '
           'encyclopedia lookup. Wiki is queried as needed.\n'
           'Ordinary search gives short replies within 5 minutes; explicit research is detailed with no overall deadline. '
           'Use view sources for references. Models process retrieved text without AI browsing tools.',
 'maps': '🗺️ Amap (mention me in groups)\n'
         'map:full place | search places:city|keyword\n'
         'search nearby:full place|keyword|radius in meters\n'
         'driving route / walking route / cycling route / transit route:origin -> destination\n'
         'custom map:name|place1;place2 | my maps | view map:name\n'
         'amap weather:city | road traffic:city|road\n'
         'More: help custom maps / advanced maps\n'
         'Abroad: Google map:place | Google route:origin -> destination\n'
         'air quality:city | local timezone:city (Google)\n'
         'set location:country city (a province alone uses its capital as a reference while '
         'retaining the original record)\n'
         'weather today | weather tomorrow; reports do not disclose your bound location.\n'
         'Amap, Google, Moji and Open-Meteo supply parallel weather data; MSN needs a configured '
         'connector.',
 'custom maps': '📍 Create a map\n'
                'custom map:weekend trip|Beijing Palace Museum;Beijing Temple of Heaven;Beijing '
                'Summer Palace\n'
                'Full places are resolved automatically. Saved maps return an image with up to 10 '
                'points.\n'
                'my maps | view map:weekend trip | view map:weekend trip|connect\n'
                'add map point:weekend trip|Beijing Beihai Park | remove map point:weekend trip|B\n'
                'delete map:weekend trip|confirm (a local recovery copy is retained)\n'
                'You can only view or edit your own maps in this chat. Group results are visible '
                'to that group. Member locations are never collected automatically. Connecting '
                'lines are illustrative, not road navigation.',
 'advanced maps': '🧭 Map tools\n'
                  'geocode:full address | reverse geocode:longitude,latitude\n'
                  'convert coordinates:gps|longitude,latitude (also baidu/gcj02)\n'
                  'administrative area:city | IP location:public IPv4 (city reference only)\n'
                  'input suggestions:city|keyword | place details:POI ID\n'
                  'polygon '
                  'search:longitude,latitude;longitude,latitude;longitude,latitude|keyword\n'
                  'measure distance:origin -> destination (driving distance)\n'
                  'nearby traffic:full place|radius in meters | rectangle traffic:bottom-left '
                  'coordinates|top-right coordinates\n'
                  'transit stop:city|stop name | transit line:city|line\n'
                  'transit stop ID:ID | transit line ID:ID (not live arrivals)\n'
                  'Coordinates default to GCJ-02, longitude first; do not mix Google/GPS '
                  'coordinates. Provider permissions and quotas apply. Paid services are not '
                  'enabled automatically.',
 'food map': '🍜 Food map image\nMention the bot and send food map, or use it in a direct message. The image lists published venues by category with addresses and ratings.\n'
             'Open http://127.0.0.1:8788 on the host.\n'
             'submit food:city|full venue name|full address|category|reason\n'
             'Optionally append |original HTTPS recommendation URL. Approved submissions become '
             'public.\n'
             'Member submissions require review; superadmin submissions are included directly.\n'
             'Admins: pending food | approve food:ID | remove food:ID\n'
             'Location facts from the public CacheTide blog map retain individual original '
             'sources. QQ IDs, private addresses and personal weather bindings are not published. '
             'This is a local address.',
 'identity': '🌱 Names and care\n'
             'call me Rain | use they/them for me | my gender identity is nonbinary\n'
             'identity settings:gender identity|pronouns|name | view my identity | clear my '
             'identity\n'
             'Your latest explicit statement takes priority; HRT, clothes and nicknames do not '
             'determine identity.\n'
             'comfort me | keep me company | grounding exercise | mental health support | first '
             'aid:situation\n'
             'Care shortcuts do not add notebook records, start private chats or notify others. '
             'The chat platform may retain messages.',
 'admin': '🔧 Administration\n'
          'Group admins/superadmins: normal mode (default) | quiet mode | active mode | clear '
          'context\n'
          'Superadmins: switch model to Gemini/GPT/Claude/DeepSeek\n'
          'allowlist add/remove QQ | blocklist add/remove QQ\n'
          'important allowlist add/remove QQ | view important allowlist\n'
          'organize notebook | organize portraits | person record:QQ information\n'
          'Allowlisted users: view notebook | retract | add/remove trigger word\n'
          'CacheTide is a superadmin and should be addressed as CacheTide; only the original admin '
          'can grant new admin permissions.\n'
          'earthquake warning / latest earthquake distinguish warning references from post-event '
          'reports; no reliable countdown is provided.\n'
          'Important weather is sent at 22:30; do not disturb on pauses personal notifications. '
          'Update announcements are not posted to groups.'}


HELP.update({'interaction': 'Chat and care\nAsk a question | image:description\ncomfort me | keep me company | grounding exercise | mental health support | first aid:situation\nremind me 10 minutes rest | my reminders | cancel reminder ID\ndo not disturb on/off | clear context\nReply to a bot image and mention it with delete to retract and block that image.', 'community': 'Global community maps\nheatmap china | heatmap world (mention me in groups; private chats work directly)\nAll recognizable saved regions count by default, across chats, once per account. Single-member regions are displayed.\nNo member-list requests, enrollment or broadcast. No city, coordinate, account ID or member list is published.\nheatmap leave: exclude yourself globally | heatmap join: restore participation\nheatmap join Sichuan / France: set your own map-only coarse region without changing weather records.\nheatmap privacy explains the current rules; unknown regions are not guessed.', 'earthquakes': 'Earthquake bulletins and warning references\nlatest earthquake | earthquake warning\nCENC official post-event reports refresh every 30 minutes.\nWolfx remains a labelled fallback and warning relay. Existing explicit subscriptions remain; no unrelated group broadcasts.\nPost-event reports are not advance warnings. Missing warnings do not establish safety; no reliable countdown is provided.'})
HELP['general'] += '\nCommunity: heatmap china/world (all saved regions by default) | heatmap leave/join\nEarthquakes: official reports every 30 minutes; existing warnings remain.\nVisual help has two levels; help text CATEGORY keeps commands copyable.'


def cq_escape(text, parameter=False):
    value = str(text).replace('&', '&amp;').replace('[', '&#91;').replace(']', '&#93;')
    return value.replace(',', '&#44;') if parameter else value


def message_text(data):
    """Preserve real OneBot at/reply/image segments without letting text forge CQ commands."""
    message = data.get('message')
    if isinstance(message, list):
        parts = []
        for segment in message:
            if not isinstance(segment, dict):
                continue
            kind, info = segment.get('type'), segment.get('data', {})
            if not isinstance(info, dict):
                continue
            if kind == 'text':
                parts.append(cq_escape(info.get('text', '')))
            elif kind in {'at', 'reply', 'image'}:
                attrs = ','.join(str(k) + '=' + cq_escape(v, True) for k, v in info.items())
                parts.append('[CQ:' + kind + (',' + attrs if attrs else '') + ']')
        return ''.join(parts).strip()
    return str(data.get('raw_message') or message or '').strip()


def mention_targets(raw):
    """Read actual OneBot at segments, including segments with extra attributes."""
    targets = []
    for match in re.finditer(r"\[CQ:at,([^\]]+)\]", raw):
        qq = re.search(r"(?:^|,)qq=(\d+|all)(?:,|$)", match[1])
        if qq and qq[1] not in targets:
            targets.append(qq[1])
    return targets


def event_text(data):
    raw = message_text(data)
    cleaned = html.unescape(re.sub(r'\[CQ:[^\]]+\]', '', raw))
    cleaned = re.sub(r'[\u200b-\u200f\ufeff]', '', cleaned).strip()
    targets = mention_targets(raw)
    mentioned = str(data.get('self_id')) in targets
    if mentioned or not targets:
        alias = re.match(r'^@(?:Lucky Cat|Lucky|Yuyuko)(?:[\s/,:]+|$)', cleaned, re.I)
        if alias:
            cleaned = cleaned[alias.end():].strip()
            mentioned = True
    return raw, cleaned, mentioned


def safe_segments(text):
    """Send model output as text, allowing only validated supported Base64 images."""
    segments = []
    offset = 0
    for match in re.finditer(r'\[CQ:image,file=base64://([A-Za-z0-9+/=]+)\]', text):
        try:
            blob = base64.b64decode(match[1], validate=True)
        except ValueError:
            continue
        if not blob.startswith((b'\x89PNG\r\n\x1a\n', b'GIF87a', b'GIF89a', b'\xff\xd8\xff', b'RIFF')):
            continue
        if match.start() > offset:
            segments.append({'type': 'text', 'data': {'text': text[offset:match.start()]}})
        segments.append({'type': 'image', 'data': {'file': 'base64://' + match[1]}})
        offset = match.end()
    if offset < len(text):
        segments.append({'type': 'text', 'data': {'text': text[offset:]}})
    return segments


def reply_belongs_to(message, event):
    if not isinstance(message, dict):
        return False
    if event.get('message_type') == 'group':
        return message.get('group_id') is not None and str(message['group_id']) == str(event.get('group_id'))
    peer = message.get('peer_user_id') or message.get('user_id') or (message.get('sender') or {}).get('user_id')
    return message.get('message_type') == 'private' and str(peer) == str(event.get('user_id'))


def parse_reminder(text, now=None):
    now = now or datetime.now(TZ)
    match = re.fullmatch(r'remind me\s+(?:in\s+)?(\d+)\s*(minutes?|hours?|days?)\s+(?:(?:later|from now)\s+)?(?:to\s+)?(.+)', text, re.S | re.I)
    if match:
        amount = int(match[1])
        if amount <= 0:
            raise ValueError('Reminder delay must be greater than 0.')
        seconds = amount * {'minute': 60, 'hour': 3600, 'day': 86400}[match[2].lower().rstrip('s')]
        if seconds > 366 * 86400:
            raise ValueError('Reminders can be scheduled up to 366 days ahead.')
        return now + timedelta(seconds=seconds), match[3].strip()
    match = re.fullmatch(r'remind me\s+(today|tomorrow|\d{4}-\d{2}-\d{2})\s+(\d{1,2}[:：]\d{2})\s+(.+)', text, re.S | re.I)
    if not match:
        raise ValueError('Usage: remind me 10 minutes rest; or remind me tomorrow 08:30 go out (Beijing time).')
    try:
        date_text = match[1].lower()
        day = now.date() + timedelta(days=date_text == 'tomorrow') if date_text in {'today', 'tomorrow'} else datetime.strptime(date_text, '%Y-%m-%d').date()
        hour, minute = map(int, match[2].replace('：', ':').split(':'))
        due = datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)
    except ValueError:
        raise ValueError('Invalid date or time; check and try again.') from None
    if not now < due <= now + timedelta(days=366):
        raise ValueError('Choose a time within the next 366 days (Beijing time).')
    return due, match[3].strip()


class Features:
    REPEAT_SAME_TEXT_COOLDOWN = 3600

    def __init__(self, bot):
        self.b = bot
        self.started = time.monotonic()
        self.prefs = bot.load_json_data('bot_preferences.json', {'groups': {}, 'users': {}})
        self.prefs.setdefault('groups', {})
        self.prefs.setdefault('users', {})
        self.reminders = bot.load_json_data('reminders.json', [])
        self.last_passive = {}
        self.repeat_states = {}
        self.recent_repeats = {}
        self.last_repeated_text = {}
        self.own_group_lines = {}
        self.repeat_arrivals = {}
        self.room_generation = {}
        self.passive_pending = set()

    async def register_group(self, group):
        groups = self.prefs['groups']
        key = str(group)
        if key not in groups:
            groups[key] = {}
            await self.b.save_json_data_async('bot_preferences.json', self.prefs)
        return groups[key]

    @staticmethod
    def chime_cap(group, main_group):
        return 20 if str(group) == str(main_group) else 30

    def early_chime(self, event, count, learner):
        """Offer one earlier evaluation during active conversation, never bypass delivery limits."""
        key = str(event["group_id"])
        if count < 5 or self.prefs["groups"].get(key, {}).get("chime_extra", 0) > 0:
            return False
        if learner and learner.attention.resistance(event):
            return False
        now = time.monotonic()
        checks = vars(self).setdefault("_early_checks", {})
        if now - checks.get(key, -100) < 75:
            return False
        checks[key] = now
        return True

    def chime_threshold(self, group, main_group):
        extra = self.prefs['groups'].get(str(group), {}).get('chime_extra', 0)
        secondary = random.randint(2, 5) if str(group) != str(main_group) else 0
        return min(self.chime_cap(group, main_group), random.randint(5, 12) + secondary + extra)

    def mode(self, group):
        return self.prefs['groups'].get(str(group), {}).get('mode', 'normal')

    def active(self, group):
        return self.mode(group) in {'normal', 'active'}

    def allow_passive(self, group, feature='random', consume=True):
        if not self.active(group):
            return False
        now = time.monotonic()
        key = (str(group), feature)
        interval = {'random': 180, 'repeat': 180, 'notice': 120}.get(feature, 180)
        if now - self.last_passive.get(key, float('-inf')) < interval:
            return False
        if consume:
            self.mark_passive(group, feature)
        return True

    @staticmethod
    def _repeat_key(text):
        cleaned = re.sub(r'[\u200b-\u200f\ufeff]', '', str(text or ''))
        return re.sub(r'\s+', ' ', cleaned).strip()

    def _record_repeat_sent(self, group, text, now):
        norm = self._repeat_key(text)
        if not norm:
            return
        key = str(group)
        recent = vars(self).setdefault('recent_repeats', {}).setdefault(key, {})
        for old_text, ts in list(recent.items()):
            if now - ts >= self.REPEAT_SAME_TEXT_COOLDOWN:
                recent.pop(old_text, None)
        recent.pop(norm, None)
        recent[norm] = now
        while len(recent) > 32:
            recent.pop(next(iter(recent)))
        vars(self).setdefault('last_repeated_text', {})[key] = norm

    def is_recent_repeat(self, group, text, now=None):
        now = time.monotonic() if now is None else now
        norm = self._repeat_key(text)
        if not norm:
            return False
        key = str(group)
        if vars(self).get('last_repeated_text', {}).get(key) == norm:
            return True
        sent_at = vars(self).get('recent_repeats', {}).get(key, {}).get(norm)
        return sent_at is not None and (now - sent_at) < self.REPEAT_SAME_TEXT_COOLDOWN

    def mark_passive(self, group, feature, text=None):
        now = time.monotonic()
        key = str(group)
        self.last_passive[(key, feature)] = now
        if feature == 'repeat':
            current = vars(self).get('repeat_states', {}).get(key)
            if current is not None:
                current['sent'] = True
            repeated = text if text is not None else (current['text'] if current is not None else None)
            if repeated:
                self._record_repeat_sent(key, repeated, now)

    def note_own_group_message(self, group, message):
        if isinstance(message, list) and any(not isinstance(part, dict) or part.get('type') not in {'text', 'at'} for part in message):
            return
        raw = message_text({'message': message})
        text = html.unescape(re.sub(r'\[CQ:at,[^\]]+\]', '', raw)).strip()
        text = re.sub(r'[\u200b-\u200f\ufeff]', '', text).strip()
        key, now = str(group), time.monotonic()
        if not text or len(text)>200 or re.search(r'https?://|\[CQ:|[\r\n]', text):
            return
        current = self.repeat_states.get(key)
        if (current and current['text']==text and not current['own']
                and len(current['users'])>=2 and now-current['updated']<=90):
            return
        lines = self.own_group_lines.setdefault(key, {})
        lines.pop(text, None)
        lines[text] = now
        if len(lines)>12:
            lines.pop(next(iter(lines)))

    def is_own_group_line(self, group, text, now):
        return now-self.own_group_lines.get(str(group),{}).get(text,float('-inf'))<=300

    def repeat_active(self, group):
        current = self.repeat_states.get(str(group))
        return bool(current and (current['own'] or current.get('sent') or len(current['users'])>=2)
                    and time.monotonic()-current['updated']<=90)

    def can_interject(self, event, learner):
        group = event["group_id"]
        key = str(group)
        generation = event.get("_room_generation")
        return (key not in self.passive_pending
                and (generation is None or generation == self.room_generation.get(key))
                and not self.arriving_repeat_active(group)
                and self.allow_passive(group, "random", consume=False)
                and (learner is None or (learner.social.chime_allowed(event)
                                         and learner.attention.group_allowed(event))))

    async def send_passive(self, event, learner, send):
        """Serialize final delivery only. The caller records confirmed receipts."""
        if not self.can_interject(event, learner):
            return None
        key = str(event["group_id"])
        self.passive_pending.add(key)
        try:
            return await send()
        finally:
            self.passive_pending.discard(key)

    def note_group_arrival(self, group, user, raw, text, directed):
        key, now = str(group), time.monotonic()
        self.room_generation[key] = self.room_generation.get(key, 0) + 1
        if directed or not text or len(text)>200 or re.search(r'https?://|\[CQ:|[\r\n]', raw):
            self.repeat_arrivals.pop(key,None)
            return
        previous = self.repeat_arrivals.get(key)
        same = previous and previous[0]==text and now-previous[3]<=90
        active = (
            self.is_own_group_line(group, text, now)
            or self.is_recent_repeat(group, text, now)
            or bool(same and (previous[1] != user or previous[2]))
        )
        self.repeat_arrivals[key] = (text,user,active,now)

    def arriving_repeat_active(self, group):
        previous = self.repeat_arrivals.get(str(group))
        return bool(previous and previous[2] and time.monotonic()-previous[3]<=90)

    def observe_repeat(self, group, user, text, directed=False, trigger=False):
        """Repeat once after two different members send the same short text within 90 seconds."""
        key, now = str(group), time.monotonic()
        norm = self._repeat_key(text)
        last_repeated = vars(self).get('last_repeated_text', {})
        if norm and last_repeated.get(key) not in (None, norm):
            last_repeated.pop(key, None)
        own = self.is_own_group_line(group,text,now)
        if directed or (trigger and not own) or not text or len(text) > 200 or re.search(r'https?://|\[CQ:|[\r\n]', text):
            self.repeat_states.pop(key, None)
            return False
        if re.match(r'^(?:remind me|set location|notebook|search|ask assistant|summarize video|help|manual)', text):
            self.repeat_states.pop(key, None)
            return False
        if crisis_intent(text):
            self.repeat_states.pop(key, None)
            return False
        already_echoed = self.is_recent_repeat(group, text, now)
        previous = self.repeat_states.get(key)
        if not previous or self._repeat_key(previous['text']) != norm or now - previous['updated'] > 90:
            previous = {'text': text, 'users': set(), 'updated': now, 'sent': already_echoed, 'own': own}
            self.repeat_states[key] = previous
        elif already_echoed:
            previous['sent'] = True
        previous['users'].add(user)
        previous['updated'] = now
        return (
            not previous['own']
            and not already_echoed
            and len(previous['users']) >= 2
            and not previous['sent']
            and self.allow_passive(group, 'repeat', consume=False)
        )

    def notifications_enabled(self, user):
        return not self.prefs['users'].get(str(user), {}).get('dnd', False)

    async def command(self, text, kind, group, user, addressed, admin=False):
        if not addressed and text != 'cat help':
            return None
        help_match = re.fullmatch(r'(help text|manual text|help|manual|cat help|kitty help|butler help)(?:\s+(.+))?', text, re.I)
        if help_match:
            from help_cards import make_reply
            topic = (help_match[2] or 'general').strip().lower()
            topic = {'heatmap':'community','reminders':'interaction','earthquake':'earthquakes'}.get(topic,topic)
            return make_reply(HELP, topic, text_only=help_match[1].lower().endswith(' text'))
        if text in {'bot status', 'cat status'}:
            provider = self.b.ACTIVE_MODEL_PROVIDER
            name = {'gpt': self.b.GPT_MODEL_NAME, 'claude': self.b.CLAUDE_MODEL_NAME,
                    'deepseek': self.b.DEEPSEEK_MODEL_NAME}.get(provider)
            if not name:
                name = next(iter(self.b.AVAILABLE_CHAT_MODELS), 'No models discovered')
            return f'Online for {int((time.monotonic()-self.started)/60)} minutes | {provider}: {name}\n' + \
                f'Stickers: {len(self.b.stolen_emojis)} | Group mode: ' + {'normal': 'normal (light interaction)', 'active': 'active', 'quiet': 'quiet'}.get(self.mode(group), 'quiet') + \
                '\nStatus does not indicate API quota or guarantee model availability.'
        if text in {'quiet mode', 'active mode', 'normal mode'}:
            if kind != 'group':
                return 'Use this in the group you want to configure.'
            if not admin:
                return 'Only group admins or superadmins can change the group mode.'
            self.prefs['groups'].setdefault(str(group), {})['mode'] = {'quiet mode': 'quiet', 'active mode': 'active', 'normal mode': 'normal'}[text]
            self.repeat_states.pop(str(group), None)
            await self.b.save_json_data_async('bot_preferences.json', self.prefs)
            print('[Group preferences]:', group, text)
            return 'Enabled ' + text + ('. Repeating and random interjections are paused; direct requests still receive replies.' if text == 'quiet mode' else '. Repeating and occasional replies are enabled; random interjections are at least 5 minutes apart, counted separately for each group.')
        if text in {'do not disturb on', 'do not disturb off'}:
            self.prefs['users'].setdefault(str(user), {})['dnd'] = text == 'do not disturb on'
            await self.b.save_json_data_async('bot_preferences.json', self.prefs)
            return 'Your automatic weather and earthquake notifications are paused. Direct queries and your scheduled reminders remain available.' if text == 'do not disturb on' else 'Your previous automatic weather and earthquake notifications are restored.'
        if text == 'clear context':
            if kind == 'group' and not admin:
                return 'Only group admins or superadmins can clear group context. You can clear your own private chat.'
            session = f'group_{group}' if kind == 'group' else f'private_{user}'
            for attr in ('chat_histories', 'gpt_chat_histories', 'claude_chat_histories', 'deepseek_chat_histories'):
                getattr(self.b, attr).pop(session, None)
            if kind == 'group':
                self.b.group_unread_buffers.pop(group, None)
            return 'Short-term context for this chat is cleared. Notebook and identity records are retained.'
        if text.startswith('remind me'):
            try:
                due, content = parse_reminder(text)
            except ValueError as error:
                if not re.search(r'\d|minutes?|hours?|today|tomorrow', text, re.I):
                    return None
                return str(error)
            if not content or len(content) > 300:
                return 'Reminder content must contain 1–300 characters.'
            if sum(r.get('user') == user and r.get('status') == 'pending' for r in self.reminders) >= 20:
                return 'You already have 20 pending reminders. Cancel unwanted reminders first.'
            identifier = uuid.uuid4().hex[:8]
            record = {'id': identifier, 'user': user, 'kind': kind, 'group': group,
                      'due': due.timestamp(), 'content': content, 'status': 'pending'}
            self.reminders.append(record)
            await self.b.save_json_data_async('reminders.json', self.reminders)
            print('[Reminder created]:', identifier, due.isoformat())
            return f'Reminder scheduled {identifier}: {due:%m-%d %H:%M} (Beijing time).\nUse "cancel reminder {identifier}" to cancel.'
        if text == 'my reminders':
            rows = [f"{r['id']} | {datetime.fromtimestamp(r['due'], TZ):%m-%d %H:%M} | {r['content']}" + (' (delivery status unknown)' if r['status'] == 'uncertain' else '')
                    for r in self.reminders if r.get('user') == user and r.get('status') in {'pending', 'uncertain'}
                    and (kind == 'private' or (r.get('kind') == kind and r.get('group') == group))]
            return 'Pending reminders (Beijing time):\n' + '\n'.join(rows) if rows else 'You have no pending reminders here.'
        match = re.fullmatch(r'cancel reminder\s+([0-9a-fA-F]{8})', text)
        if match:
            record = next((r for r in self.reminders if r.get('id') == match[1].lower() and
                           r.get('user') == user and r.get('status') in {'pending', 'uncertain'}), None)
            if not record:
                return 'No pending reminder belonging to you was found.'
            record['status'] = 'cancelled'
            await self.b.save_json_data_async('reminders.json', self.reminders)
            return 'This reminder was cancelled.'
        return None

    async def deliver_due(self, now=None):
        now = time.time() if now is None else now
        for record in list(self.reminders):
            if record.get('status') != 'pending' or record.get('due', now+1) > now or record.get('retry_at', 0) > now:
                continue
            ws = self.b.active_ws
            if record['kind'] == 'group' and ws is not None and not getattr(ws, 'group_enabled', True):
                continue
            if now - record['due'] > 86400:
                record['status'] = 'expired'
                print('[Reminder expired]:', record['id'], 'Offline for more than a day; record retained for review')
            else:
                if ws is None:
                    continue
                try:
                    if record['user'] in self.b.BLACKLIST_QQ:
                        continue
                    segments = ([{'type': 'at', 'data': {'qq': str(record['user'])}}] if record['kind'] == 'group' else [])
                    segments.append({'type': 'text', 'data': {'text': 'Reminder: ' + record['content']}})
                    await ws.send(json.dumps({'action': 'send_group_msg' if record['kind'] == 'group' else 'send_private_msg',
                        'params': {'group_id' if record['kind'] == 'group' else 'user_id': record['group'] if record['kind'] == 'group' else record['user'], 'message': segments}}))
                    record['status'] = 'delivered'
                    print('[Reminder delivered]:', record['id'])
                except asyncio.TimeoutError:
                    record['status'] = 'uncertain'
                    print('[Reminder receipt unknown]:', record['id'], 'No automatic resend; check with my reminders')
                except Exception as error:
                    record['retry_at'] = now + 60
                    print('[Reminder awaiting retry]:', record['id'], type(error).__name__)
            await self.b.save_json_data_async('reminders.json', self.reminders)

    async def reminder_loop(self):
        while True:
            try:
                await self.deliver_due()
            except Exception as error:
                print('[Reminder loop error]:', type(error).__name__)
            await asyncio.sleep(15)

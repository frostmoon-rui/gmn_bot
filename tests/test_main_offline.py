"""Load pure functions and handlers from the AST, avoiding live imports and real data initialization."""
import ast
import asyncio
import base64
import copy
import hashlib
import html
import json
import random
import sqlite3
import tempfile
import re
import sys
import time
import unittest
from collections import defaultdict
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import auto_evolution
from bot_extensions import Extensions, province_capital
from bot_features import Features, HELP, event_text, message_text, safe_segments, reply_belongs_to
from bot_care import care_reply
from bot_runtime import OneBotSocket, SessionDispatcher, EventDeduplicator
from reply_style import parse_search_request
from media_separation import MediaSeparation, kugou_search_url, parse_command as parse_media_command
from open_music import OfficialMusic, OpenMusic, netease_search_url
from sticker_store import sticker_reply_probability
from vision_recognition import ImageDownloadTooLarge, VISION_INLINE_LIMIT


def handler_environment():
    source = Path(__file__).resolve().parents[1] / 'gemini_bot.py'
    wanted = {'morning_command', 'sticker_morning_command', 'is_meow_only', 'is_callable_trigger', 'matches_trigger', 'handle_message_event', 'quick_reply', 'strip_zero_width_chars', 'extract_image_segments',
              'is_sticker_image', 'image_mime', 'send_multiline_messages', 'claude_model_score', 'main',
              'build_system_prompt', 'get_current_time_str', 'model_system_prompt', 'portrait_reference',
              'clean_and_process_tags', 'extract_province_keyword'}
    wanted.add('handle_group_notice_async')
    tree = ast.parse(source.read_text(encoding='utf-8'))
    constants = {'PROVINCE_KEYWORDS', 'ENGLISH_PROVINCE_NAMES'}
    selected = [node for node in tree.body if
        (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in wanted) or
        (isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id in constants for target in node.targets))]
    scope = dict(globals(), MASTER_QQ=10001, HUSBAND_QQ=10002, BLACKLIST_QQ=set(), WHITELIST_QQ=set(),
        ACTIVE_TRIGGERS={'Lucky Cat'}, ACTIVE_MODEL_PROVIDER='gemini', AVAILABLE_CHAT_MODELS=['test-model'],
        GPT_MODEL_NAME='test-gpt', CLAUDE_MODEL_NAME='test-claude', DEEPSEEK_MODEL_NAME='test-deepseek',
        session_actor=ContextVar('test_actor', default=None), self_last_message_ids=defaultdict(list), msg_cache={}, regions_data={},
        group_repeat_tracker=defaultdict(lambda: ['', 0]), group_unread_buffers=defaultdict(list),
        group_msg_counters=defaultdict(int), group_trigger_targets=defaultdict(lambda: 10),
        stolen_emojis=[], quick_tasks=set(), quick_cooldowns={}, mimo_question_sessions=set(),
        chat_histories=defaultdict(list), gpt_chat_histories=defaultdict(list),
        claude_chat_histories=defaultdict(list), deepseek_chat_histories=defaultdict(list),
        REGIONS_FILE='regions.json', save_json_data=lambda *args: None)
    async def save(*args):
        pass
    scope['data_store'] = SimpleNamespace(load=lambda name, default: copy.deepcopy(default), save=lambda *args: None)
    scope['save_json_data_async'] = save
    scope['load_json_data'] = lambda name, default: copy.deepcopy(default)
    scope['is_superadmin'] = lambda user: int(user) == scope['MASTER_QQ']
    scope['start_food_map'] = lambda root: None
    scope['setting'] = lambda name, default='': default
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(source), 'exec'), scope)
    defaults = next(node for node in tree.body if isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == 'GENERIC_TRIGGERS' for target in node.targets))
    scope['GENERIC_TRIGGERS'] = ast.literal_eval(defaults.value)
    scope['features'] = Features(SimpleNamespace(**scope))
    return scope


class MainTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.scope = handler_environment()
        self.sent = []
        async def send(raw):
            self.sent.append(json.loads(raw))
        self.ws = SimpleNamespace(send=send)
        async def extension_send(ws, kind, group, user, text):
            await ws.send(json.dumps({'text': text}))
        self.scope['extensions'] = SimpleNamespace(command=AsyncMock(return_value=None), observe=AsyncMock(),
            send=extension_send, send_weather=extension_send, people={}, important={},
            earthquake_monitor=AsyncMock(), weather_alert_monitor=AsyncMock())
        async def multiline(ws, action, params, text):
            await ws.send(json.dumps({'text': text}))
        self.scope['send_multiline_messages'] = multiline

    async def test_private_image_only_sticker_reaches_vision(self):
        event = self.event('[CQ:image,file=sample.jpg,sub_type=1,url=https://example.invalid/sticker.jpg]')
        event['message_type'] = 'private'
        event.pop('group_id')
        self.scope.update(download_image_as_bytes=AsyncMock(return_value=(b'pixels', 'image/jpeg')),
                          describe_image_via_ai=AsyncMock(return_value='Hug back!'),
                          save_stolen_emoji_async=AsyncMock(), call_gemini_with_history=AsyncMock())
        await self.scope['handle_message_event'](self.ws, event)
        self.scope['describe_image_via_ai'].assert_awaited_once()
        self.scope['call_gemini_with_history'].assert_not_awaited()
        self.scope['save_stolen_emoji_async'].assert_not_awaited()
        self.assertEqual(self.sent[-1]['text'], 'Hug back!')

    def test_echoed_system_tags_never_write_state(self):
        save = Mock()
        self.scope.update(admins=SimpleNamespace(phrasing=lambda text, user: text),
                          save_json_data=save, sync_save_notebook=save)
        clean = self.scope['clean_and_process_tags']
        for tag in ('RECORD', 'FEELING_UPDATE', 'PORTRAIT_UPDATE', 'SCHEDULE_DONE'):
            tagged = f'[{tag}: Example | copied text]'
            self.assertEqual(clean('Hi ' + tagged, 10, 'Test', tagged), 'Hi')
        save.assert_not_called()

    async def test_group_notices_default_on_with_local_quiet_and_cooldown(self):
        handle = self.scope['handle_group_notice_async']
        event = {'notice_type': 'group_increase', 'group_id': 20, 'user_id': 10, 'self_id': 999}
        await handle(self.ws, dict(event, notice_type='group_upload'))
        await handle(self.ws, event)
        await handle(self.ws, dict(event, notice_type='group_decrease'))
        self.assertEqual(len(self.sent), 1)
        self.assertIn('[CQ:at,qq=10]', self.sent[0]['text'])

        features = self.scope['features']
        await features.command('quiet mode', 'group', 21, 10, True, True)
        await handle(self.ws, dict(event, group_id=21))
        self.assertEqual(len(self.sent), 1)
        await handle(self.ws, dict(event, group_id=22, notice_type='group_decrease'))
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[1]['params']['group_id'], 22)

    async def test_media_reply_runs_before_chat_addressing(self):
        worker = Mock()
        worker.start.return_value = None
        self.scope['media_separation'] = worker
        event = self.event('[CQ:reply,id=42][CQ:at,qq=11] separate audio')
        await self.scope['handle_message_event'](self.ws, event)
        self.assertEqual(worker.start.call_args.args, (self.ws, event, '42', None, False))

    async def test_audio_link_requests_use_music_worker(self):
        url = 'https://example.test/music'
        worker = Mock()
        worker.start.return_value = None
        self.scope['open_music'] = worker
        event = self.event('/download audio' + ' ' + url)
        await self.scope['handle_message_event'](self.ws, event)
        worker.start.assert_called_once_with(self.ws, event, 'link', url)
        self.assertEqual(self.sent, [])

    async def test_audio_download_accepts_a_quoted_file(self):
        worker = Mock()
        worker.start.return_value = None
        self.scope['open_music'] = worker
        event = self.event('[CQ:reply,id=42][CQ:at,qq=11] /download audio')
        await self.scope['handle_message_event'](self.ws, event)
        worker.start.assert_called_once_with(self.ws, event, 'attachment', 42)
        self.assertEqual(self.sent, [])

    async def test_mentioned_music_command_accepts_compact_syntax(self):
        worker = Mock()
        worker.start.return_value = None
        self.scope['open_music'] = worker
        event = self.event('play music:Example', True)
        await self.scope['handle_message_event'](self.ws, event)
        worker.start.assert_called_once_with(self.ws, event, 'search', 'Example')
        self.assertEqual(self.sent, [])

    async def test_mentioned_artist_followup_runs_before_normal_chat(self):
        worker = Mock()
        worker.followup.return_value = 'Signal - Example Band'
        worker.start.return_value = None
        self.scope['open_music'] = worker
        event = self.event('Example Band', True)
        await self.scope['handle_message_event'](self.ws, event)
        worker.followup.assert_called_once_with(event, 'Example Band')
        worker.start.assert_called_once_with(self.ws, event, 'search', 'Signal - Example Band')
        self.assertEqual(self.sent, [])

    async def test_music_search_respects_mentions(self):
        await self.scope['handle_message_event'](self.ws, self.event('[CQ:at,qq=11] /kugou music Example'))
        self.assertEqual(self.sent, [])
        await self.scope['handle_message_event'](self.ws, self.event('/kugou music Example'))
        self.assertEqual(len(self.sent), 1)
        self.assertIn('https://www.kugou.com/', self.sent[0]['text'])

    async def test_morning_greeting_at_night_replies_without_weather(self):
        self.scope['datetime'] = Mock()
        self.scope['datetime'].now.side_effect = lambda tz: datetime(2026, 11, 12, 21, tzinfo=tz)
        self.scope['regions_data']['10'] = {'location': 'Test City'}
        self.scope['fetch_weather_info'] = AsyncMock()
        await self.scope['handle_message_event'](self.ws, self.event('good morning', True))
        self.assertEqual(self.sent, [{'text': 'Good evening, meow!'}])
        self.scope['fetch_weather_info'].assert_not_awaited()

    async def test_gemini_greeting_uses_clock_instead_of_message_period(self):
        self.scope['datetime'] = Mock()
        self.scope['datetime'].now.side_effect = lambda tz: datetime(2026, 11, 12, 21, tzinfo=tz)
        generate = AsyncMock(return_value=SimpleNamespace(text='Good evening! How was your day?'))
        self.scope['client'] = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate)))
        self.scope['gemini_content_config'] = dict
        await self.scope['handle_message_event'](self.ws, self.event('good morning', True))
        self.assertEqual(self.sent, [{'text': 'Good evening! How was your day?'}])
        self.assertIn('21:00', generate.call_args.kwargs['contents'])
        self.assertIn('evening', generate.call_args.kwargs['contents'])

    async def test_sleep_and_wake_updates_are_group_scoped(self):
        await self.scope['handle_message_event'](self.ws, self.event("I'm going to sleep", True))
        self.assertIn((20, 10), self.scope['features'].sleep_records)
        other = self.event("I'm awake", True)
        other['group_id'] = 21
        await self.scope['handle_message_event'](self.ws, other)
        self.assertIn((20, 10), self.scope['features'].sleep_records)
        await self.scope['handle_message_event'](self.ws, self.event("I'm awake", True))
        self.assertEqual(self.scope['features'].sleep_records, {})

    async def test_autonomy_pacing_delivers_four_bubbles_in_order(self):
        from unittest.mock import patch

        send = handler_environment()['send_multiline_messages']
        socket = SimpleNamespace(send=AsyncMock(side_effect=[{"message_id": i} for i in range(1, 5)]))
        plan = SimpleNamespace(parts=("One", "Two", "Three", "Four"), delays=(0.8, 1.4, 2.5), initial=0.5)
        with patch("asyncio.sleep", new_callable=AsyncMock) as delay:
            ids = await send(socket, 'send_group_msg', {'group_id': 20, 'message': '[CQ:at,qq=10]'},
                             'unused', pacing=plan)
        self.assertEqual(ids, ['1', '2', '3', '4'])
        self.assertEqual([call.args[0] for call in delay.await_args_list], [0.5, 0.8, 1.4, 2.5])
        sent = [json.loads(call.args[0])['params']['message'] for call in socket.send.await_args_list]
        self.assertEqual([body[-1]['data']['text'] for body in sent], list(plan.parts))
        self.assertEqual([len(body) for body in sent], [2, 1, 1, 1])

    async def test_paced_delivery_failure_does_not_replay_an_already_sent_bubble(self):
        from unittest.mock import patch

        send = handler_environment()['send_multiline_messages']
        socket = SimpleNamespace(send=AsyncMock(side_effect=[{"message_id": 1}, ConnectionError("offline")]))
        plan = SimpleNamespace(parts=("One", "Two", "Three"), delays=(0.8, 1.4), initial=0)
        with patch("asyncio.sleep", new_callable=AsyncMock):
            with self.assertRaises(ConnectionError):
                await send(socket, 'send_private_msg', {'user_id': 10}, 'unused', pacing=plan)
        self.assertEqual(socket.send.await_count, 2)

    async def test_autonomy_decision_uses_the_host_native_dispatcher(self):
        from unittest.mock import patch

        action = {'tool': 'status', 'args': {}}
        self.scope['autonomy_bridge'] = SimpleNamespace(decide=AsyncMock(return_value=('tool', action)), note_room=lambda *args: None)
        with patch('bot_actions.dispatch', new_callable=AsyncMock) as dispatch:
            await self.scope['handle_message_event'](self.ws, self.event('autonomy run status', True))
        dispatch.assert_awaited_once()
        self.assertEqual(dispatch.await_args.args[1], action)
        self.assertEqual(self.sent, [])

    async def test_model_action_calls_weather_instead_of_sending_json(self):
        self.scope['extensions'].weather_at = AsyncMock()
        self.scope['call_gemini_with_history'] = AsyncMock(return_value='[BOT_ACTION: {"tool":"weather","args":{"location":"Madagascar"}}]')
        await self.scope['handle_message_event'](self.ws, self.event('Could you check the conditions there?', True))
        self.scope['extensions'].weather_at.assert_awaited_once_with(self.ws, 'group', 20, 10, 'Madagascar', 'today')
        self.assertNotIn('[BOT_ACTION:', json.dumps(self.sent))

    async def test_explicit_quoted_photo_is_fetched_and_recognized_not_collected(self):
        blob = b'\x89PNG\r\n\x1a\n' + b'x' * 24
        original = {'message_type': 'group', 'group_id': 20, 'user_id': 11,
            'sender': {'nickname': 'Example'}, 'raw_message': '[CQ:image]',
            'message': [{'type': 'image', 'data': {'url': 'https://example.invalid/photo.png', 'subType': 0}}]}
        async def send(raw):
            request = json.loads(raw)
            if request.get('action') == 'get_msg':
                return original
            self.sent.append(request)
        self.ws.send = send
        self.scope['download_image_as_bytes'] = AsyncMock(return_value=(blob, 'image/png'))
        self.scope['describe_image_via_ai'] = AsyncMock(return_value='Visible text: voltage 12 V')
        self.scope['save_stolen_emoji_async'] = AsyncMock()
        self.scope['cached_sticker_description'] = AsyncMock()
        self.scope['call_gemini_with_history'] = AsyncMock(return_value='It says 12 V.')
        self.scope['clean_and_process_tags'] = lambda text, *args: text
        await self.scope['handle_message_event'](
            self.ws, self.event('[CQ:reply,id=123] What does this mean?', True))
        self.scope['describe_image_via_ai'].assert_awaited_once_with(
            blob, 'image/png', question='What does this mean?')
        self.scope['save_stolen_emoji_async'].assert_not_awaited()
        self.scope['call_gemini_with_history'].assert_not_awaited()
        self.assertIn('12 V', self.sent[-1]['text'])

    async def test_embedded_quote_prefers_structured_photo_over_placeholder(self):
        blob = b'\x89PNG\r\n\x1a\n' + b'x' * 24
        event = self.event('Identify this image', True)
        event['reply'] = {'user_id': 11, 'raw_message': '[CQ:image]',
            'message': [{'type': 'image', 'data': {'url': 'https://example.invalid/photo.png'}}]}
        self.scope['download_image_as_bytes'] = AsyncMock(return_value=(blob, 'image/png'))
        self.scope['describe_image_via_ai'] = AsyncMock(return_value='')
        self.scope['call_gemini_with_history'] = AsyncMock()
        await self.scope['handle_message_event'](self.ws, event)
        self.scope['download_image_as_bytes'].assert_awaited_once_with('https://example.invalid/photo.png', for_vision=True)
        self.scope['describe_image_via_ai'].assert_awaited_once()
        self.scope['call_gemini_with_history'].assert_not_awaited()
        self.assertEqual(len(self.sent), 1)

    async def test_explicit_photo_download_failure_does_not_ask_text_model_to_guess(self):
        self.scope['download_image_as_bytes'] = AsyncMock(return_value=(None, None))
        self.scope['call_gemini_with_history'] = AsyncMock()
        await self.scope['handle_message_event'](self.ws, self.event(
            'Describe this image [CQ:image,url=https://example.invalid/missing.png]', True))
        self.scope['call_gemini_with_history'].assert_not_awaited()
        self.assertEqual(len(self.sent), 1)

    async def test_large_explicit_photo_reports_the_download_limit(self):
        self.scope['download_image_as_bytes'] = AsyncMock(side_effect=ImageDownloadTooLarge('24 MiB'))
        self.scope['describe_image_via_ai'] = AsyncMock()
        await self.scope['handle_message_event'](self.ws, self.event(
            'Describe this image [CQ:image,url=https://example.invalid/large.png]', True))
        self.scope['download_image_as_bytes'].assert_awaited_once_with(
            'https://example.invalid/large.png', for_vision=True)
        self.scope['describe_image_via_ai'].assert_not_awaited()
        self.assertIn('24 MiB', self.sent[-1]['text'])

    async def test_ordinary_photo_without_recognition_request_is_not_recognized_or_collected(self):
        blob = b'\x89PNG\r\n\x1a\n' + b'x' * 24
        self.scope['download_image_as_bytes'] = AsyncMock(return_value=(blob, 'image/png'))
        self.scope['describe_image_via_ai'] = AsyncMock()
        self.scope['save_stolen_emoji_async'] = AsyncMock()
        self.scope['call_gemini_with_history'] = AsyncMock(return_value='Hello.')
        self.scope['clean_and_process_tags'] = lambda text, *args: text
        await self.scope['handle_message_event'](self.ws, self.event(
            'Hello [CQ:image,url=https://example.invalid/photo.png]', True))
        self.scope['describe_image_via_ai'].assert_not_awaited()
        self.scope['save_stolen_emoji_async'].assert_not_awaited()

    def event(self, text, mention=False):
        return {'post_type': 'message', 'message_type': 'group', 'self_id': 999, 'user_id': 10,
            'group_id': 20, 'message_id': 1, 'sender': {'nickname': 'test'},
            'raw_message': ('[CQ:at,qq=999] ' if mention else '') + text}

    async def test_mention_only_on_a_quoted_music_card_starts_the_music_worker(self):
        worker = Mock()
        worker.start.return_value = None
        self.scope['open_music'] = worker
        original = {'message': [{'type': 'music', 'data': {'type': '163', 'id': 42, 'title': 'Example'}}]}
        event = self.event('', True) | {'reply': original}
        await self.scope['handle_message_event'](self.ws, event)
        worker.start.assert_called_once_with(self.ws, event, 'card', (None, '', original))
        self.assertEqual(self.sent, [])

    async def test_owner_private_evolution_command_writes_persistent_pause(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.scope["__file__"] = str(root / "gemini_bot.py")
            event = self.event("pause automatic evolution") | {"message_type": "private", "user_id": 10001}
            await self.scope["handle_message_event"](self.ws, event)
            self.assertEqual(auto_evolution.state(root), (1, "", None))
            self.assertIn("Automatic evolution paused", self.sent[-1]["text"])

    async def test_normal_discussion_of_manual_stays_silent(self):
        self.scope['features'].prefs['groups']['20'] = {'mode': 'quiet'}
        await self.scope['handle_message_event'](self.ws, self.event('manual'))
        self.assertEqual(self.sent, [])
        self.scope['extensions'].command.assert_not_called()

    async def test_other_users_location_cannot_be_overwritten(self):
        await self.scope['handle_message_event'](self.ws, self.event('set location:Anhui Province 123456', True))
        self.assertEqual(self.scope['regions_data'], {})
        self.assertIn('You can only change your own', self.sent[0]['text'])

    async def test_private_quick_support_skips_main_model_and_memory(self):
        event = self.event('comfort me', True)
        self.assertTrue(self.scope['quick_reply'](self.ws, event))
        tasks = list(self.scope['quick_tasks'])
        await asyncio.gather(*tasks)
        self.assertIn('I am listening', self.sent[0]['text'])
        self.assertEqual(self.scope['regions_data'], {})

    async def test_status_works_without_live_models(self):
        await self.scope['handle_message_event'](self.ws, self.event('bot status', True))
        self.assertIn('test-model', self.sent[0]['text'])

    async def test_quick_help_accepts_multiword_english_topic(self):
        self.assertTrue(self.scope['quick_reply'](self.ws, self.event('help custom maps', True)))
        await asyncio.gather(*list(self.scope['quick_tasks']))
        self.assertIn('view map:', self.sent[0]['text'])
        self.assertIn('|connect', self.sent[0]['text'])

    def test_system_prompt_requires_english_and_has_valid_research_plan(self):
        self.scope.update(safe_read_notebook=lambda: {}, schedule_data=[], feelings_data={},
            portraits_data={}, WEEKDAY_MAP=['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'])
        prompt = self.scope['build_system_prompt']()
        self.assertIn('Always reply in English', prompt)
        self.assertIn('private records or retrieved sources', prompt)
        plan = re.search(r'\[SEARCH_REQUEST: (\{[^\n]+\})\]', prompt)[1]
        self.assertEqual(json.loads(plan)['mode'], 'wiki')
        self.assertIsNone(re.search(r'[\u3400-\u9fff]', prompt))

    def test_legacy_private_portraits_are_read_without_renaming(self):
        original = {'\u62db\u8d22\u732b': {'visual': 'legacy visual'},
            '\u5927\u4e3b\u4eba': {'visual': 'legacy admin'},
            '\u7537\u4e3b\u4eba': {'visual': 'legacy partner'}}
        self.scope['portraits_data'] = original
        snapshot = copy.deepcopy(original)
        self.assertEqual(self.scope['portrait_reference']('Lucky Cat')['visual'], 'legacy visual')
        self.assertEqual(self.scope['portrait_reference']('original admin')['visual'], 'legacy admin')
        self.assertEqual(self.scope['portrait_reference']('admin partner')['visual'], 'legacy partner')
        self.assertEqual(original, snapshot)

    def test_english_locations_match_upstream_earthquake_regions(self):
        extract = self.scope['extract_province_keyword']
        self.assertEqual(extract('Anhui Hefei'), '\u5b89\u5fbd')
        self.assertEqual(extract('Inner Mongolia Hohhot'), '\u5185\u8499\u53e4')
        self.assertEqual(extract('\u5b89\u5fbd\u7701'), '\u5b89\u5fbd')
        self.assertEqual(extract('Tokyo Japan'), '')

    def test_english_location_placeholders_are_never_saved(self):
        self.scope.update(admins=SimpleNamespace(phrasing=lambda text, user: text), portraits_data={},
            feelings_data={}, PORTRAITS_FILE='unused', FEELINGS_FILE='unused')
        for placeholder in ('your area', 'unknown', 'local', 'nearby', '\u6240\u5728\u5730\u533a'):
            answer = self.scope['clean_and_process_tags']('[REGION_UPDATE: 10 | '+placeholder+']', 10, 'Test')
            self.assertEqual(answer, '')
        self.assertEqual(self.scope['regions_data'], {})

    def test_model_feeling_tags_are_hidden_without_persisting(self):
        save = Mock()
        self.scope.update(
            admins=SimpleNamespace(phrasing=lambda text, user: text),
            feelings_data={}, FEELINGS_FILE='unused', save_json_data=save,
        )
        clean = self.scope['clean_and_process_tags']
        self.assertEqual(clean('Hi [FEELING_UPDATE: Test | hidden', 10, 'Test'), 'Hi')
        self.assertEqual(self.scope['feelings_data'], {})
        save.assert_not_called()
        self.assertEqual(clean('Hi [FEELING_UPDATE: Test | friendly]', 10, 'Test'), 'Hi')
        self.assertEqual(self.scope['feelings_data'], {})
        save.assert_not_called()

    async def test_search_is_triggered_by_model_plan_not_question_keywords(self):
        plan = {'query': 'Current safety standards for a material', 'mode': 'latest', 'topic': ''}
        self.scope['call_gemini_with_history'] = AsyncMock(return_value='[SEARCH_REQUEST: ' + json.dumps(plan) + ']')
        self.scope['extensions'].start_model_search = Mock(return_value='I will check the sources.')
        await self.scope['handle_message_event'](self.ws, self.event('Does this regulation still apply？', True))
        self.scope['extensions'].start_model_search.assert_called_once()
        self.assertEqual(self.scope['extensions'].start_model_search.call_args.args[-1], plan)
        self.assertEqual(self.sent[0]['text'], 'I will check the sources.')

    async def test_quoted_story_does_not_follow_the_person_who_quoted_it(self):
        model = self.scope['call_gemini_with_history'] = AsyncMock(return_value='Here!')
        self.scope['clean_and_process_tags'] = lambda text, *args: text
        event = self.event('Why?', True)
        event['reply'] = {'user_id': 43, 'sender': {'nickname': 'Other'},
                          'raw_message': 'I picked up dinner'}
        await self.scope['handle_message_event'](self.ws, event)
        first = model.call_args.args[1]
        self.assertEqual(first.count('I picked up dinner'), 1)
        self.assertIn('"author"', first)
        await self.scope['handle_message_event'](self.ws, self.event('Are you alive?', True) | {'message_id': 2})
        self.assertEqual(model.await_count, 2)
        self.assertNotIn('dinner', model.call_args.args[1])
        self.assertTrue(model.call_args.kwargs['transient'])

    async def test_two_groups_chat_without_restart_or_shared_context(self):
        self.scope['call_gemini_with_history'] = AsyncMock(return_value='I hear you')
        self.scope['clean_and_process_tags'] = lambda text, *args: text
        for group, text in ((20, 'Hello Lucky Cat'), (21, 'Lucky Cat are you there'), (20, 'Lucky Cat is back')):
            data = self.event(text, True)
            data['group_id'] = group
            await self.scope['handle_message_event'](self.ws, data)
        self.assertEqual([call.args[0] for call in self.scope['call_gemini_with_history'].call_args_list],
                         ['group_20', 'group_21', 'group_20'])
        self.assertEqual(len(self.sent), 3)

    async def test_group_chime_feedback_persists_and_only_delays_that_group(self):
        self.scope['group_trigger_targets'].update({20: 10, 21: 17})
        self.scope['features'].b.save_json_data_async = AsyncMock()
        self.scope['save_json_data_async'] = self.scope['features'].b.save_json_data_async
        await self.scope['handle_message_event'](self.ws, self.event('the bot is annoying'))
        features = self.scope['features']
        self.assertEqual(features.prefs['groups']['20']['chime_extra'], 5)
        self.assertEqual(self.scope['group_trigger_targets'], {20: 15, 21: 17})
        self.assertEqual(self.sent, [])
        features.b.save_json_data_async.assert_awaited_with('bot_preferences.json', features.prefs)
        for _ in range(30):
            self.assertIn(features.chime_threshold(20, 20), range(10, 21))
            self.assertIn(features.chime_threshold(21, 20), range(7, 21))

        self.scope['setting'] = lambda name, default='': '20' if name == 'MAIN_GROUP_ID' else default
        self.scope['group_trigger_targets'].update({20: 19, 21: 29})
        for group, cap in ((20, 20), (21, 30)):
            features.prefs['groups'].setdefault(str(group), {})['chime_extra'] = 100
            self.assertEqual(features.chime_threshold(group, 20), cap)
            event = self.event('the bot is annoying')
            event['group_id'] = group
            await self.scope['handle_message_event'](self.ws, event)
            self.assertIn(features.chime_threshold(group, 20), range(cap - 3, cap + 1))

    async def test_model_can_decline_a_passive_chime(self):
        from active_learning import ActiveLearning
        from social_learning import SILENCE

        self.scope['active_learning'] = ActiveLearning(self.scope['data_store'])
        self.scope['group_trigger_targets'][20] = 1
        model = AsyncMock(return_value=SILENCE)
        self.scope['call_gemini_with_history'] = model
        await self.scope['handle_message_event'](self.ws, self.event('The observatory is open'))
        self.assertIn(SILENCE, model.await_args.args[1])
        self.assertTrue(model.await_args.kwargs['transient'])
        self.assertEqual(self.sent, [])

    async def test_random_chime_works_in_each_group_and_repeat_does_not_block_it(self):
        self.scope['features'].language = 'en'
        reaction = 'Sounds like the perfect day to stay under the covers.'
        self.scope['call_gemini_with_history'] = AsyncMock(return_value=reaction)
        self.scope['features'].mark_passive(20, 'repeat')
        for group, text in ((20, 'It is raining outside'), (21, 'Have you eaten')):
            self.scope['group_trigger_targets'][group] = 1
            data = self.event(text)
            data['group_id'] = group
            await self.scope['handle_message_event'](self.ws, data)
        calls = self.scope['call_gemini_with_history'].call_args_list
        self.assertEqual([call.args[0] for call in calls], ['group_20', 'group_21'])
        self.assertTrue(all(call.kwargs['is_random'] for call in calls))
        self.assertEqual(len(self.sent),2)
        self.assertEqual([message['text'] for message in self.sent], [reaction, reaction])
        self.assertTrue(all('[SPLIT]' not in message['text'] for message in self.sent))

    async def test_daily_slash_commands_work_with_other_mentions_in_quiet_groups(self):
        self.scope['features'].prefs['groups']['20'] = {'mode': 'quiet'}
        for command in ('/daily piggy', '/ daily fortune'):
            event = self.event('')
            event['message'] = [
                {'type': 'at', 'data': {'qq': '11'}},
                {'type': 'text', 'data': {'text': f' {command} '}},
            ]
            await self.scope['handle_message_event'](self.ws, event)
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(all('set location' in message['text'] for message in self.sent))

    async def test_morning_greeting_with_other_mention_and_stickers(self):
        self.scope['features'].prefs['groups']['20'] = {'mode': 'quiet'}
        self.scope['download_image_as_bytes'] = AsyncMock(return_value=(b'image', 'image/png'))
        from unittest.mock import patch
        local = AsyncMock(return_value='Good morning')
        stub = patch("vision_answer.local_text", local)
        stub.start()
        self.addCleanup(stub.stop)
        for segment in (
            {'type': 'text', 'data': {'text': 'Good morning'}},
            {'type': 'image', 'data': {'summary': '[' + 'Good morning' + ']'}},
            {'type': 'image', 'data': {'url': 'https://example.invalid/sticker', 'subType': 1}},
        ):
            event = self.event('')
            event['message'] = [{'type': 'at', 'data': {'qq': '11'}}, segment]
            await self.scope['handle_message_event'](self.ws, event)
        self.assertEqual(len(self.sent), 3)
        local.assert_awaited_once()

    async def test_sticker_greeting_timeout_backoff_and_qq_com_cn_direct(self):
        fn = self.scope['sticker_morning_command']
        if hasattr(fn, '_cooldown_state'):
            delattr(fn, '_cooldown_state')
        self.scope['download_image_as_bytes'] = AsyncMock(side_effect=TimeoutError('slow'))
        raw1 = '[CQ:image,file=a.png,url=https://multimedia.nt.qq.com.cn/a,subType=1]'
        raw2 = '[CQ:image,file=b.png,url=https://multimedia.nt.qq.com.cn/b,subType=1]'
        raw3 = '[CQ:image,file=c.png,url=https://multimedia.nt.qq.com.cn/c,subType=1]'

        self.assertEqual(await fn(raw1), (False, False))
        # Same sticker URL/file is skipped during per-item cooldown
        self.assertEqual(await fn(raw1), (False, False))
        self.assertEqual(self.scope['download_image_as_bytes'].await_count, 1)
        # Second distinct timeout triggers global short backoff
        self.assertEqual(await fn(raw2), (False, False))
        self.assertEqual(await fn(raw3), (False, False))
        self.assertEqual(self.scope['download_image_as_bytes'].await_count, 2)

        # Verify download_image_as_bytes bypasses proxy for NTQQ *.qq.com.cn hosts
        src = (Path(__file__).resolve().parents[1] / 'gemini_bot.py').read_text(encoding='utf-8')
        self.assertIn('"qq.com.cn"', src)

    async def test_real_mention_of_someone_else_overrides_text_alias(self):
        call = self.scope['call_gemini_with_history'] = AsyncMock()
        self.scope['group_trigger_targets'][20] = 1
        event = self.event('')
        event['message'] = [
            {'type': 'at', 'data': {'name': 'Member', 'qq': '11'}},
            {'type': 'text', 'data': {'text': '@Lucky Cat good morning'}},
        ]
        await self.scope['handle_message_event'](self.ws, event)
        self.assertEqual(self.sent, [])
        call.assert_not_awaited()


    async def test_meows_and_generic_names_do_not_trigger_group_replies(self):
        call = self.scope['call_gemini_with_history'] = AsyncMock()
        self.scope['ACTIVE_TRIGGERS'].update({'meow', 'kitty'})
        for user in (10, 11):
            self.scope['group_trigger_targets'][20] = 1
            event = self.event('meow')
            event['user_id'] = user
            await self.scope['handle_message_event'](self.ws, event)
        self.scope['group_trigger_targets'][20] = 30
        await self.scope['handle_message_event'](self.ws, self.event('kitty test'))
        self.assertEqual(self.sent, [])
        call.assert_not_awaited()

    def test_custom_trigger_requires_a_leading_name_and_boundary(self):
        match = self.scope['matches_trigger']
        words = {'Moon Cat'}
        self.assertTrue(match('Moon Cat', words))
        self.assertTrue(match('Moon Cat, hello', words))
        self.assertFalse(match('look at Moon Cat', words))
        self.assertFalse(match('Moon Catextra', words))

    async def test_bot_origin_chain_stays_silent_and_human_chain_only_gets_one_echo(self):
        features = self.scope['features']
        self.scope['call_gemini_with_history'] = AsyncMock(return_value='Side comment')
        line = 'The stars are all out tonight'
        features.note_own_group_message(20,[{'type':'at','data':{'qq':'10'}},
                                            {'type':'text','data':{'text':' '+line}}])
        self.scope['group_trigger_targets'][20] = 1
        for user in (10,11,12):
            await self.scope['handle_message_event'](self.ws,self.event(line) | {'user_id':user})
        self.assertEqual(self.sent,[])
        self.scope['call_gemini_with_history'].assert_not_awaited()
        self.scope['group_trigger_targets'][21] = 99
        for user in (10,11):
            await self.scope['handle_message_event'](self.ws,self.event(line) | {'user_id':user,'group_id':21})
        features.note_own_group_message(21,line)  # Simulate the receipt of the human-origin echo.
        self.scope['group_trigger_targets'][21] = 1
        await self.scope['handle_message_event'](self.ws,self.event(line) | {'user_id':12,'group_id':21})
        self.assertEqual(len(self.sent),1)
        self.assertEqual(self.sent[0]['params']['group_id'],21)
        self.scope['call_gemini_with_history'].assert_not_awaited()

    async def test_new_chain_cancels_an_in_flight_random_chime(self):
        line = 'The stars are all out tonight'
        features = self.scope['features']
        features.note_group_arrival(20,10,line,line,False)

        async def respond(*args, **kwargs):
            features.note_group_arrival(20,11,line,line,False)
            return 'Side comment'

        self.scope['group_trigger_targets'][20] = 1
        self.scope['call_gemini_with_history'] = AsyncMock(side_effect=respond)
        await self.scope['handle_message_event'](self.ws,self.event(line))
        self.assertEqual(self.sent,[])
        self.scope['call_gemini_with_history'].assert_awaited_once()

    async def test_repeater_main_flow_and_no_bot_self_loop(self):
        for user in (10, 11, 12, 999):
            data = self.event('hahaha')
            data['user_id'] = user
            await self.scope['handle_message_event'](self.ws, data)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]['params']['group_id'], 20)
        self.assertEqual(self.sent[0]['params']['message'][0]['data']['text'], 'hahaha')

    async def test_repeater_never_double_sends_after_gap_or_send_timeout(self):
        from unittest.mock import patch

        clock = [2000.0]
        with patch('bot_features.time.monotonic', side_effect=lambda: clock[0]):
            for user in (10, 11):
                await self.scope['handle_message_event'](self.ws, self.event('same meme') | {'user_id': user})
            self.assertEqual(len(self.sent), 1)

            # 7 minutes later, sticker + two new members continue the exact same repeat chain
            clock[0] += 420.0
            await self.scope['handle_message_event'](
                self.ws, self.event('[CQ:image,file=a.png,subType=1]') | {'user_id': 12}
            )
            self.scope['call_gemini_with_history'] = AsyncMock(return_value='Side comment')
            self.scope['group_trigger_targets'][20] = 1
            for user in (13, 14):
                await self.scope['handle_message_event'](self.ws, self.event('same meme') | {'user_id': user})
            self.assertEqual(len(self.sent), 1)
            self.scope['call_gemini_with_history'].assert_not_awaited()

            # Uncertain receipt (TimeoutError) on send must not allow a second echo on next user
            attempts = 0
            async def timeout_once(raw):
                nonlocal attempts
                attempts += 1
                raise asyncio.TimeoutError()
            self.ws.send = timeout_once
            await self.scope['handle_message_event'](self.ws, self.event('burst') | {'user_id': 20, 'group_id': 25})
            with self.assertRaises(asyncio.TimeoutError):
                await self.scope['handle_message_event'](self.ws, self.event('burst') | {'user_id': 21, 'group_id': 25})
            await self.scope['handle_message_event'](self.ws, self.event('burst') | {'user_id': 22, 'group_id': 25})
            self.assertEqual(attempts, 1)

    async def test_uncached_reply_to_bot_is_restored_from_napcat(self):
        self.ws.send = AsyncMock(return_value={'group_id': 20, 'user_id': 999,
            'sender': {'user_id': 999, 'nickname': 'Lucky Cat'}, 'message': 'Previous bot message'})
        self.scope['call_gemini_with_history'] = AsyncMock(return_value='Go ahead')
        self.scope['clean_and_process_tags'] = lambda text, *args: text
        data = self.event('[CQ:reply,id=321]Continue chatting')
        await self.scope['handle_message_event'](self.ws, data)
        self.assertEqual(json.loads(self.ws.send.call_args_list[0].args[0])['action'], 'get_msg')
        self.assertEqual(self.scope['call_gemini_with_history'].call_count, 1)
        self.assertIn('Previous bot message', self.scope['call_gemini_with_history'].call_args.args[1])

    async def test_reply_cache_from_another_group_does_not_activate_this_group(self):
        self.scope['features'].prefs['groups']['20'] = {'mode': 'quiet'}
        self.scope['msg_cache'][321] = {'group_id': 21, 'message_type': 'group', 'user_id': 999, 'text': 'Another group'}
        self.ws.send = AsyncMock(return_value={'group_id': 21, 'user_id': 999, 'message': 'Another group'})
        self.scope['call_gemini_with_history'] = AsyncMock()
        data = self.event('[CQ:reply,id=321]Continue chatting')
        await self.scope['handle_message_event'](self.ws, data)
        self.scope['call_gemini_with_history'].assert_not_called()

    def test_ordinary_small_png_is_not_a_sticker_but_gif_is(self):
        png = b'\x89PNG\r\n\x1a\n' + b'\x00' * 8 + (100).to_bytes(4, 'big') * 2
        self.assertFalse(self.scope['is_sticker_image']({'file': 'photo.png'}, 'image/png', png))
        self.assertFalse(self.scope['is_sticker_image']({'url': 'https://example.com/sticker/photo.gif'}, 'image/gif', png))
        self.assertFalse(self.scope['is_sticker_image']({'subType': 2}, 'image/png', png))
        self.assertTrue(self.scope['is_sticker_image']({'subType': 1}, 'image/png', png))
        self.assertFalse(self.scope['is_sticker_image']({'subType': 1}, 'image/png', png + b'\0' * (1024 * 1024)))
        self.assertTrue(self.scope['is_sticker_image']({}, 'image/gif', b'GIF89a' + b'\x00'*20))
        self.assertFalse(self.scope['image_mime'](b'<html>error</html>'))

    def test_claude_minor_version_is_sorted(self):
        score = self.scope['claude_model_score']
        names = ['claude-opus-4-6', 'claude-opus-4-8', 'claude-opus-4-7']
        self.assertEqual(sorted(names, key=score, reverse=True)[0], 'claude-opus-4-8')

    async def test_main_receives_while_handler_waits_for_napcat_receipt(self):
        scope = self.scope
        queue = asyncio.Queue()
        await queue.put(json.dumps(self.event('bot status', True)))
        second_group = self.event('bot status', True)
        second_group['group_id'] = 21
        await queue.put(json.dumps(second_group))
        transmitted = []
        class Raw:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            def __aiter__(self):
                return self
            async def __anext__(self):
                return await queue.get()
            async def send(self, payload):
                request = json.loads(payload)
                transmitted.append(request)
                await queue.put(json.dumps({'echo': request['echo'], 'status': 'ok', 'retcode': 0,
                    'data': {'message_id': 333}}))
        raw = Raw()
        background = []
        async def idle(*args):
            await asyncio.Event().wait()
        def spawn(coro):
            task = asyncio.create_task(coro)
            background.append(task)
            return task
        async def deliver(ws, kind, group, user, text):
            await ws.send(json.dumps({'action': 'send_group_msg', 'params': {'group_id': group,
                'message': [{'type': 'text', 'data': {'text': text}}]}}))
        extensions = self.scope['extensions']
        extensions.spawn = spawn
        extensions.migrate_locations = AsyncMock()
        extensions.nightly = idle
        extensions.send = deliver
        scope.update(OneBotSocket=OneBotSocket, SessionDispatcher=SessionDispatcher,
            EventDeduplicator=EventDeduplicator, WS_URL='ws://local-test',
            VideoSummaries=lambda bot: SimpleNamespace(observe=lambda event: None, command=AsyncMock(return_value=None)),
            Extensions=lambda bot: extensions, Features=lambda bot: self.scope['features'],
            websockets=SimpleNamespace(connect=lambda *args, **kwargs: raw,
                exceptions=SimpleNamespace(ConnectionClosed=ConnectionError)))
        for name in ('init_chat_models', 'init_claude_models', 'init_deepseek_models', 'init_mimo_models', 'init_gpt_models'):
            scope[name] = lambda: None
        scope['prepare_stolen_emoji_store'] = AsyncMock()
        scope['background_periodic_monitor'] = idle
        import os
        import tempfile
        from gmn_host_adapter import enabled

        configured = os.environ.get('ENABLE_AUTONOMY')
        switch = True if configured is None else configured
        if enabled(switch):
            try:
                import gmn_autonomy
            except ImportError:
                self.skipTest('Install the optional package to test enabled main startup')
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        # Cleanups run LIFO. Cancelling a to_thread waiter does not stop
        # its SQLite worker. Join this test's isolated executor before
        # Windows unlinks the database, after the producers stop below.
        self.addAsyncCleanup(asyncio.get_running_loop().shutdown_default_executor)
        scope['__file__'] = str(Path(temporary.name) / 'gemini_bot.py')
        settings = {'GROUP_CHAT_ACCOUNT': '999'}
        if configured is not None:
            settings['ENABLE_AUTONOMY'] = configured
        scope['setting'] = lambda name, default='': settings.get(name, default)
        recovery = AsyncMock()
        scope["auto_evolution"] = SimpleNamespace(recover_at_startup=recovery, command_action=auto_evolution.command_action)
        main = asyncio.create_task(scope['main']())
        try:
            async with asyncio.timeout(2):
                while scope['self_last_message_ids'].get('group_20') != [333] or scope['self_last_message_ids'].get('group_21') != [333]:
                    await asyncio.sleep(0)
            self.assertIn('test-model', transmitted[0]['params']['message'][0]['data']['text'])
            recovery.assert_awaited_once()
            self.assertEqual(recovery.call_args.args[1], 999)
            self.assertEqual(scope['msg_cache'][333]['user_id'], 999)
            self.assertEqual({request['params']['group_id'] for request in transmitted}, {20, 21})
            self.assertEqual(scope.get('autonomy_bridge') is not None, enabled(switch))
            self.assertEqual((Path(temporary.name) / 'autonomy.local.sqlite3').exists(), enabled(switch))
        finally:
            main.cancel()
            await asyncio.gather(main, return_exceptions=True)
            for task in background:
                task.cancel()
            await asyncio.gather(*background, return_exceptions=True)


class EnglishExtensionTests(unittest.IsolatedAsyncioTestCase):
    def extension(self):
        # Bypass constructors that load runtime files; tests never open real private records.
        ext = Extensions.__new__(Extensions)
        ext.b = SimpleNamespace(save_json_data_async=AsyncMock())
        ext.people = {}
        return ext

    async def test_english_identity_commands_keep_private_schema(self):
        ext = self.extension()
        args = (None, 'private', 0, 10, False, False)
        await ext.command('call me Rain Fox', *args)
        await ext.command('use they/them for me', *args)
        await ext.command('my gender identity is nonbinary', *args)
        record = ext.people['10']['identity']
        self.assertEqual((record['address'], record['pronouns'], record['gender']), ('Rain Fox', 'they/them', 'nonbinary'))
        self.assertEqual(set(record), {'address', 'pronouns', 'gender', 'source', 'updated'})
        await ext.command('clear my identity', *args)
        self.assertNotIn('identity', ext.people['10'])

    async def test_ask_assistant_selects_pro_and_search_selects_flash(self):
        ext = self.extension()
        ext.search_users = set()
        ext.search_job = AsyncMock()
        def spawn(coro):
            task = asyncio.create_task(coro)
            self.addAsyncCleanup(asyncio.wait_for, task, timeout=2)
            return task
        ext.spawn = spawn
        for command, model in (('ask assistant', 'gemini-research'), ('search', 'mimo-v2.6-flash')):
            ext.search_users.clear()
            reply = await ext.command(command+':Explain capacitance', None, 'private', 0, 10, False, True)
            self.assertEqual(reply, '')
            self.assertEqual(ext.search_job.call_args.args[-1], model)

    def test_english_province_and_legacy_private_location_are_supported(self):
        self.assertEqual(province_capital('Anhui Province'), 'Anhui Hefei')
        self.assertEqual(province_capital('anhui'), 'Anhui Hefei')
        self.assertEqual(province_capital('\u5b89\u5fbd\u7701'), '\u5b89\u5fbd \u5408\u80a5')
        self.assertIsNone(province_capital('Anhui Hefei'))

    def test_google_labels_request_english_and_localized_fallback_preserves_wire_keys(self):
        ext = self.extension()
        raw = {'places': [{'displayName': {'text': '\u672a\u6536\u5f55\u5730\u70b9'},
            'formattedAddress': '\u672a\u6536\u5f55\u5730\u5740', 'googleMapsUri': 'https://maps.google.com/?cid=1'}]}
        snapshot = copy.deepcopy(raw)
        ext.maps_post = Mock(return_value=raw)
        answer = ext.map_lookup('search places', 'Example Place')
        self.assertIn('unavailable in English', answer)
        self.assertIsNone(re.search(r'[\u3400-\u9fff]', answer))
        self.assertEqual(raw, snapshot)
        self.assertEqual(ext.maps_post.call_args.args[1]['languageCode'], 'en')

    def test_every_conversation_provider_uses_the_shared_english_system_prompt(self):
        # Inspect call wiring without importing the main module or touching API keys.
        source = (Path(__file__).resolve().parents[1] / 'gemini_bot.py').read_text(encoding='utf-8')
        tree = ast.parse(source)
        by_name = {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for name in ('call_deepseek_with_history', 'call_claude_with_history', 'call_gpt_with_history', '_call_model_with_history'):
            self.assertTrue(any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'model_system_prompt'
                for node in ast.walk(by_name[name])), name)
        for name in ('call_mimo_organizer', 'call_mimo_direct_question'):
            self.assertIn('English', ast.get_source_segment(source, by_name[name]), name)


class AccountRoutingTests(unittest.IsolatedAsyncioTestCase):
    def test_private_ignored_peers_are_scoped_to_receiving_account(self):
        ws = OneBotSocket(None, {}, group_account='999', private_ignored={'998': [20, '21']})
        event = {'post_type': 'message', 'message_type': 'private'}
        ws.self_id = 998
        self.assertFalse(ws.allows_event(dict(event, user_id=20)))
        self.assertFalse(ws.allows_event(dict(event, user_id='21')))
        self.assertTrue(ws.allows_event(dict(event, user_id=22)))
        ws.self_id = 999
        self.assertTrue(ws.allows_event(dict(event, user_id=20)))

    async def test_only_configured_account_can_handle_groups(self):
        raw = SimpleNamespace(send=AsyncMock())
        ws = OneBotSocket(raw, {}, group_account='999')
        group = {'post_type': 'message', 'message_type': 'group', 'group_id': 20}
        private = {'post_type': 'message', 'message_type': 'private'}
        for account in (None, 998):
            ws.self_id = account
            self.assertFalse(ws.allows_event(group))
            self.assertFalse(ws.allows_event({'post_type': 'notice', 'group_id': 20}))
            self.assertTrue(ws.allows_event(private))
            for action in ('send_group_msg', 'get_qun_album_list'):
                with self.assertRaises(PermissionError):
                    await ws.send(json.dumps({'action': action, 'params': {'group_id': 20}}))
        raw.send.assert_not_called()
        ws.self_id = 999
        self.assertTrue(ws.allows_event(group))
        self.assertTrue(ws.allows_event(private))


class PreferredOneBotTests(unittest.IsolatedAsyncioTestCase):
    async def test_prefers_secondary_only_when_listening(self):
        from unittest.mock import patch
        from bot_runtime import preferred_onebot_endpoint

        primary = 'ws://127.0.0.1:3001'
        writer = Mock()
        with patch('bot_runtime.asyncio.open_connection', AsyncMock(side_effect=[OSError(), (None, writer)])) as connect:
            self.assertEqual(await preferred_onebot_endpoint(primary, '127.0.0.2'), primary)
            self.assertEqual(await preferred_onebot_endpoint(primary, '127.0.0.2'), 'ws://127.0.0.2:3001')
        connect.assert_awaited_with('127.0.0.2', 3001)
        writer.close.assert_called_once()


class OneBotLogoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_stops_only_after_two_consecutive_verified_offline_samples(self):
        from bot_runtime import stop_onebot_after_logout

        samples = iter([False, False, True, False, TimeoutError(), False, False])
        actions = []
        async def send(payload):
            action = json.loads(payload)['action']
            actions.append(action)
            if action == 'get_login_info':
                return {'user_id': 998}
            if action == 'get_status':
                sample = next(samples)
                if isinstance(sample, Exception):
                    raise sample
                return {'online': sample, 'good': True}
            self.assertEqual(action, 'bot_exit')
            raise ConnectionError('receiver exited')

        await stop_onebot_after_logout(SimpleNamespace(send=send, closed=False), '998', interval=0)
        self.assertEqual(actions, ['get_login_info', 'get_status'] * 7 + ['bot_exit'])

    async def test_never_checks_status_or_stops_another_account(self):
        from bot_runtime import stop_onebot_after_logout

        ws = SimpleNamespace(closed=False)
        async def send(payload):
            ws.closed = True
            self.assertEqual(json.loads(payload)['action'], 'get_login_info')
            return {'user_id': 999}

        ws.send = AsyncMock(side_effect=send)
        await stop_onebot_after_logout(ws, '998', interval=0)
        ws.send.assert_awaited_once()

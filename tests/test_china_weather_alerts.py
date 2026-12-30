"""Offline tests for CMA official weather alerts and public tiered earthquake/weather monitors."""
import ast
import asyncio
from datetime import datetime, timedelta
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image, ImageDraw
from bot_extensions import Extensions
from bot_runtime import OneBotActionRejected
from china_weather_alerts import (
    ChinaWeatherAlerts,
    TZ,
    as_provider_payload,
    match_china_alerts,
    parse_area_parts,
    parse_cma_payload,
)
from earthquake_feed import is_china_event
from weather_delivery import render_report
from weather_providers import merge_weather
from weather_report import format_weather
from weather_status import LABELS as STATUS_LABELS, footer_lines


def _sample_cma_payload(now: datetime, rows: list[list] | None = None) -> str:
    ts_recent = (now - timedelta(minutes=15)).strftime('%Y%m%d%H%M%S')
    ts_old = (now - timedelta(hours=5)).strftime('%Y%m%d%H%M%S')
    if rows is None:
        rows = [
            ['黑龙江省哈尔滨市', f'1010501-{ts_recent}-9602.html', '126.64', '45.76', 'hlj-hrb-1', '1',
             '黑龙江省哈尔滨市发布道路冰雪黄色预警信号'],
            ['黑龙江省', f'10105-{ts_recent}-0501.html', '126.64', '45.76', 'hlj-prov-1', '2',
             '黑龙江省发布寒潮蓝色预警信号'],
            ['黑龙江省齐齐哈尔市', f'1010502-{ts_recent}-0503.html', '123.95', '47.34', 'hlj-qqhr-1', '3',
             '黑龙江省齐齐哈尔市发布寒潮橙色预警信号'],
            ['黑龙江省哈尔滨市南岗区', f'101050101-{ts_recent}-0601.html', '126.66', '45.75', 'hlj-ng-blue', '4',
             '黑龙江省哈尔滨市南岗区发布大风蓝色预警信号'],
            ['黑龙江省哈尔滨市南岗区', f'101050101-{ts_recent}-0602.html', '126.66', '45.75', 'hlj-ng-yellow', '5',
             '黑龙江省哈尔滨市南岗区发布大风黄色预警信号'],
            ['北京市', f'101010100-{ts_old}-0601.html', '116.40', '39.90', 'bj-old-1', '6',
             '北京市发布大风蓝色预警信号'],
        ]
    return 'var alarminfo=' + json.dumps({'count': str(len(rows)), 'data': rows}, ensure_ascii=False)


class CmaParserAndMatchTests(unittest.TestCase):
    def test_parse_area_parts_handles_provinces_cities_counties_and_municipalities(self):
        self.assertEqual(parse_area_parts('黑龙江省哈尔滨市'), ('黑龙江', '哈尔滨', ''))
        self.assertEqual(parse_area_parts('黑龙江省哈尔滨市南岗区'), ('黑龙江', '哈尔滨', '南岗'))
        self.assertEqual(parse_area_parts('黑龙江省'), ('黑龙江', '', ''))
        self.assertEqual(parse_area_parts('北京市朝阳区'), ('北京', '北京', '朝阳'))
        self.assertEqual(parse_area_parts('上海市'), ('上海', '上海', ''))
        self.assertEqual(parse_area_parts('新疆维吾尔自治区塔城地区乌苏市'), ('新疆', '塔城', '乌苏'))
        self.assertEqual(parse_area_parts('黑龙江省南岗区*哈尔滨'), ('黑龙江', '哈尔滨', '南岗'))
        self.assertEqual(parse_area_parts('南岗区*哈尔滨'), ('', '哈尔滨', '南岗'))

    def test_parse_and_match_respects_hierarchy_and_country_boundaries(self):
        now = datetime(2026, 12, 30, 12, 0, tzinfo=TZ)
        alerts = parse_cma_payload(_sample_cma_payload(now), now=now)
        self.assertEqual(len(alerts), 6)

        # Harbin city user gets Harbin city + Heilongjiang province, NOT Qiqihar or Nangang county
        hrb = match_china_alerts(alerts, '黑龙江省哈尔滨市')
        self.assertEqual({a['id'] for a in hrb}, {'hlj-hrb-1', 'hlj-prov-1'})
        self.assertEqual(hrb[0]['id'], 'hlj-hrb-1')  # Yellow (rank 2) sorted ahead of Blue (rank 1)

        # English Harbin binding resolves cleanly via google_location
        hrb_en = match_china_alerts(
            alerts,
            'Harbin',
            {'country_code': 'CN', 'formatted_address': 'Harbin, Heilongjiang, China', 'locality_en': 'Harbin'},
        )
        self.assertEqual({a['id'] for a in hrb_en}, {'hlj-hrb-1', 'hlj-prov-1'})

        # District-specific user also matches county alerts in that district
        nangang = match_china_alerts(alerts, '黑龙江省哈尔滨市南岗区')
        self.assertEqual({a['id'] for a in nangang}, {'hlj-hrb-1', 'hlj-prov-1', 'hlj-ng-blue', 'hlj-ng-yellow'})

        # Province-only binding with allow_capital_reference=False matches ONLY province-level alerts
        prov_only = match_china_alerts(
            alerts,
            '黑龙江',
            {'country_code': 'CN', 'effective_location': '黑龙江 哈尔滨', 'capital_reference': True},
            allow_capital_reference=False,
        )
        self.assertEqual([a['id'] for a in prov_only], ['hlj-prov-1'])

        # Non-CN binding never matches CMA alerts
        self.assertEqual(match_china_alerts(alerts, 'Tokyo', {'country_code': 'JP'}), [])

    def test_provider_payload_merges_into_weather_card_and_suppresses_google_404_alert_notice(self):
        now = datetime(2026, 12, 30, 12, 0, tzinfo=TZ)
        alerts = parse_cma_payload(_sample_cma_payload(now), now=now)
        matched = match_china_alerts(alerts, '黑龙江省哈尔滨市')
        cma_en = as_provider_payload(matched, localized_zh=False, now=now)
        self.assertTrue(cma_en['alerts_only'])
        # Privacy: no bound city or Chinese area name leaks in English payload
        dumped = json.dumps(cma_en, ensure_ascii=False)
        self.assertNotIn('哈尔滨', dumped)
        self.assertIn('Road Snow & Ice', dumped)

        base = {
            'source': 'Amap', 'local_date': '2026-12-30', 'timezone': 'Asia/Shanghai',
            'temp': -18, 'desc': 'Clear', 'hours': [{'time': '2026-12-30T12:00+08:00', 'temp': -18}],
            'days': [{'date': '2026-12-30', 'minTemperature': {'degrees': -24}, 'maxTemperature': {'degrees': -15}}],
        }
        merged = merge_weather([('Amap', base), ('CMA Weather Alerts', cma_en)])
        merged['provider_status'] = {
            'Amap': 'data retrieved',
            'Google': 'partial: alerts=HTTP 404',
            'CMA Weather Alerts': 'partial: alerts only',
        }
        report = format_weather(merged, 'today')
        self.assertIn('Road Snow & Ice / Yellow', str(report))
        self.assertIn('Cold Wave / Blue', str(report))

        lines = footer_lines(merged, {**STATUS_LABELS, 'unknown': 'Unavailable'})
        self.assertIn('CMA Alerts', lines[0])
        self.assertNotIn('alerts unavailable', lines[1])
        self.assertNotIn('temporarily unavailable', lines[1])

        # Active CMA alerts render passively inside the top weather card banner with issued timestamp
        drawn_texts = []
        orig_text = ImageDraw.ImageDraw.text
        def capture_text(draw, xy, text, *args, **kwargs):
            drawn_texts.append(str(text))
            return orig_text(draw, xy, text, *args, **kwargs)
        with patch.object(ImageDraw.ImageDraw, 'text', capture_text):
            img = Image.open(BytesIO(render_report(report)))
        self.assertEqual(img.width, 1800)
        joined = '\n'.join(drawn_texts)
        self.assertIn('Road Snow & Ice / Yellow · 12-30 11:45', joined)
        self.assertNotIn('哈尔滨', joined)
        self.assertTrue(drawn_texts[-2].startswith('Sources:'))
        self.assertLess(
            drawn_texts.index('Weather alerts'),
            drawn_texts.index('Daily forecast'),
        )

    def test_main_keeps_earthquake_monitor_and_omits_proactive_weather_alert_push(self):
        source = Path(__file__).resolve().parents[1] / 'gemini_bot.py'
        tree = ast.parse(source.read_text(encoding='utf-8'))
        main_fn = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == 'main')
        attrs = {node.attr for node in ast.walk(main_fn) if isinstance(node, ast.Attribute)}
        self.assertIn('earthquake_monitor', attrs)
        self.assertNotIn('weather_alert_monitor', attrs)

    def test_is_china_event_classification(self):
        self.assertTrue(is_china_event({'location': '四川宜宾市珙县'}))
        self.assertTrue(is_china_event({'location': '台湾花莲县海域'}))
        self.assertTrue(is_china_event({'location': '新疆阿克苏地区'}))
        self.assertFalse(is_china_event({'location': '日本本州东岸远海'}))
        self.assertFalse(is_china_event({'location': '智利北部'}))


class PublicAlertMonitorTests(unittest.IsolatedAsyncioTestCase):
    def _make_extensions(self, *, regions=None, people=None, important=None, groups_prefs=None,
                         users_prefs=None, blacklist=None, master_qq=10001, main_group=90001):
        ext = Extensions.__new__(Extensions)
        ext.important = dict(important or {})
        ext.people = dict(people or {})
        ext.earthquake_deliveries = {}
        ext.weather_alert_deliveries = {}
        ext.admins = SimpleNamespace(phrasing=lambda text, user: text, allowed=lambda uid: int(uid) == master_qq)

        groups_prefs = dict(groups_prefs or {})
        users_prefs = dict(users_prefs or {})
        features = SimpleNamespace(
            prefs={'groups': groups_prefs, 'users': users_prefs},
            mode=lambda gid: groups_prefs.get(str(gid), {}).get('mode', 'normal'),
            notifications_enabled=lambda uid: not users_prefs.get(str(uid), {}).get('dnd', False),
        )
        ext.b = SimpleNamespace(
            active_ws=None,
            MAIN_GROUP_ID=main_group,
            MASTER_QQ=master_qq,
            BLACKLIST_QQ=set(blacklist or ()),
            WHITELIST_QQ=set(),
            regions_data=dict(regions or {}),
            features=features,
            save_json_data_async=AsyncMock(),
        )
        sent = []

        async def fake_send(ws, kind, group, user, text):
            sent.append({'kind': kind, 'group': group, 'user': user, 'text': text})

        ext.send = fake_send
        ws = SimpleNamespace(self_id=99999, group_enabled=True)
        return ext, ws, sent

    async def test_public_earthquake_alerts_work_without_important_whitelist_and_respect_tiers(self):
        ext, ws, sent = self._make_extensions(
            regions={
                '10001': {'location': '黑龙江省哈尔滨市'},  # MASTER_QQ
                '20002': {'location': '四川成都市'},       # regular user in active group 90001
                '20003': {'location': '四川绵阳市'},       # regular user with DND on
                '20004': {'location': '四川宜宾市'},       # blacklisted user
                '20005': {'location': '黑龙江省齐齐哈尔市'},  # regular user in active group 90002
            },
            people={
                '10001': {'last_group_id': 90001},
                '20002': {'last_group_id': 90001},
                '20003': {'last_group_id': 90001},
                '20004': {'last_group_id': 90001},
                '20005': {'last_group_id': 90002},
            },
            important={},  # Explicitly empty!
            groups_prefs={'90001': {'mode': 'normal'}, '90002': {'mode': 'normal'}, '90003': {'mode': 'quiet'}},
            users_prefs={'20003': {'dnd': True}},
            blacklist={20004},
        )

        # 1) M5.3 Sichuan report at age=2700s (tests >1800s blind-spot fix!) + M3.8 Heilongjiang report + M4.8 Japan report
        events = [
            {'id': 'eq-sc-53', 'dedup_ids': ['eq-sc-53'], 'time': '2026-12-30 10:30:00',
             'location': '四川宜宾市珙县', 'magnitude': 5.3, 'depth': 12.0,
             'kind': 'earthquake_report', 'source': 'CENC official', 'age_seconds': 2700},
            {'id': 'eq-hlj-38', 'dedup_ids': ['eq-hlj-38'], 'time': '2026-12-30 10:40:00',
             'location': '黑龙江绥化市', 'magnitude': 3.8, 'depth': 10.0,
             'kind': 'earthquake_report', 'source': 'CENC official', 'age_seconds': 600},
            {'id': 'eq-jp-48', 'dedup_ids': ['eq-jp-48'], 'time': '2026-12-30 10:45:00',
             'location': '日本本州东岸远海', 'magnitude': 4.8, 'depth': 30.0,
             'kind': 'earthquake_report', 'source': 'CENC official', 'age_seconds': 300},
        ]
        ext.earthquakes = SimpleNamespace(reports=AsyncMock(return_value=events), warnings=AsyncMock(return_value=[]))

        count = await ext.poll_earthquakes_once(ws)
        self.assertEqual(count, 4)

        # Tier 1: M5.3 Sichuan broadcast to 90001 and 90002 (NOT quiet 90003), no @user
        group_broadcasts = [m for m in sent if m['kind'] == 'group' and m['user'] is None]
        self.assertEqual({m['group'] for m in group_broadcasts}, {90001, 90002})
        self.assertTrue(all('四川宜宾市珙县' in m['text'] for m in group_broadcasts))

        # Tier 2 for M5.3 Sichuan: 20002 is in 90001 which already received Tier 1 -> no redundant group @;
        # 20003 has DND; 20004 is blacklisted.
        sc_personal = [m for m in sent if m['user'] in {20002, 20003, 20004}]
        self.assertEqual(sc_personal, [])

        # Tier 2 for M3.8 Heilongjiang: MASTER_QQ (10001) gets private with epicenter; 20005 gets redacted group @ in 90002
        hlj_master = [m for m in sent if m['user'] == 10001]
        self.assertEqual(len(hlj_master), 1)
        self.assertEqual(hlj_master[0]['kind'], 'private')
        self.assertIn('黑龙江绥化市', hlj_master[0]['text'])

        hlj_member = [m for m in sent if m['user'] == 20005]
        self.assertEqual(len(hlj_member), 1)
        self.assertEqual(hlj_member[0]['kind'], 'group')
        self.assertEqual(hlj_member[0]['group'], 90002)
        self.assertNotIn('黑龙江', hlj_member[0]['text'])
        self.assertNotIn('齐齐哈尔', hlj_member[0]['text'])

        # M4.8 Japan neither broadcasts nor matches any user
        self.assertFalse(any('日本' in m['text'] for m in sent))

        # Second poll deduplicates everything -> 0 new sends
        self.assertEqual(await ext.poll_earthquakes_once(ws), 0)

    async def test_weather_alert_monitor_cold_start_seeds_then_pushes_new_only_with_privacy(self):
        now = datetime.now(TZ)
        initial_payload = _sample_cma_payload(now)
        ts_new = (now - timedelta(minutes=5)).strftime('%Y%m%d%H%M%S')
        updated_rows = json.loads(initial_payload.split('=', 1)[1])['data'] + [
            ['黑龙江省哈尔滨市', f'1010501-{ts_new}-0403.html', '126.64', '45.76', 'hlj-hrb-new-blizzard', '9',
             '黑龙江省哈尔滨市发布暴雪橙色预警信号'],
            ['黑龙江省哈尔滨市南岗区', f'101050101-{ts_new}-0601.html', '126.66', '45.75', 'hlj-ng-new-blue', '10',
             '黑龙江省哈尔滨市南岗区发布大风蓝色预警信号'],
            ['黑龙江省哈尔滨市南岗区', f'101050101-{ts_new}-0602.html', '126.66', '45.75', 'hlj-ng-new-yellow', '11',
             '黑龙江省哈尔滨市南岗区发布大风黄色预警信号'],
        ]
        updated_payload = 'var alarminfo=' + json.dumps({'count': str(len(updated_rows)), 'data': updated_rows}, ensure_ascii=False)
        payloads = [initial_payload, initial_payload, updated_payload, updated_payload]

        def fetch(_url):
            return payloads.pop(0) if len(payloads) > 1 else payloads[0]

        ext, ws, sent = self._make_extensions(
            regions={
                '10001': {'location': '黑龙江省哈尔滨市'},       # MASTER_QQ -> private
                '20002': {'location': '黑龙江省哈尔滨市南岗区'},  # group 90001 -> redacted group @
                '20003': {'location': '黑龙江省哈尔滨市'},       # DND -> skipped
                '20004': {'location': 'Tokyo', 'google_location': {'country_code': 'JP'}},
            },
            people={'10001': {'last_group_id': 90001}, '20002': {'last_group_id': 90001}},
            users_prefs={'20003': {'dnd': True}},
        )
        ext.china_alerts = ChinaWeatherAlerts(fetch=fetch)

        # 1) Cold start seeds baseline -> 0 sends
        self.assertEqual(await ext.poll_weather_alerts_once(ws), 0)
        self.assertEqual(sent, [])
        self.assertIn('_initialized', ext.weather_alert_deliveries)

        # 2) Same payload again -> still 0 sends
        ext.china_alerts._cache = None
        self.assertEqual(await ext.poll_weather_alerts_once(ws), 0)
        self.assertEqual(sent, [])

        # 3) New alerts arrive -> 10001 gets Blizzard Orange privately; 20002 gets Blizzard Orange + Gale Yellow (NOT Gale Blue!) redacted in group
        ext.china_alerts._cache = None
        self.assertEqual(await ext.poll_weather_alerts_once(ws), 2)
        m_master = next(m for m in sent if m['user'] == 10001)
        self.assertEqual(m_master['kind'], 'private')
        self.assertIn('Blizzard', m_master['text'])
        self.assertIn('黑龙江省哈尔滨市', m_master['text'])

        m_member = next(m for m in sent if m['user'] == 20002)
        self.assertEqual(m_member['kind'], 'group')
        self.assertIn('Blizzard', m_member['text'])
        self.assertIn('Gale (Yellow', m_member['text'])
        self.assertNotIn('Gale (Blue', m_member['text'])
        self.assertNotIn('哈尔滨', m_member['text'])
        self.assertNotIn('南岗', m_member['text'])

        # 4) Repeat poll -> deduplicated, 0 sends
        ext.china_alerts._cache = None
        self.assertEqual(await ext.poll_weather_alerts_once(ws), 0)

    async def test_private_onebot_rejection_falls_back_to_known_non_quiet_group_with_redaction(self):
        now = datetime.now(TZ)
        ts_new = (now - timedelta(minutes=5)).strftime('%Y%m%d%H%M%S')
        cma_payload = 'var alarminfo=' + json.dumps({
            'count': '1',
            'data': [['黑龙江省哈尔滨市', f'1010501-{ts_new}-0403.html', '126.64', '45.76', 'hlj-fallback-1', '1',
                      '黑龙江省哈尔滨市发布暴雪橙色预警信号']],
        }, ensure_ascii=False)

        ext, ws, sent = self._make_extensions(
            regions={
                '10001': {'location': '黑龙江省哈尔滨市'},  # MASTER_QQ: private first, has last_group_id 90001
                '20002': {'location': '黑龙江省哈尔滨市', 'last_greet_by_group': {'90002': '2026-12-30'}},  # missing from people.json, has greet group
                '20003': {'location': '黑龙江省哈尔滨市'},  # missing from people.json & no known group
                '20004': {'location': '黑龙江省哈尔滨市'},  # only known group is quiet (90003)
            },
            people={
                '10001': {'last_group_id': 90001},
                '20004': {'last_group_id': 90003},
            },
            groups_prefs={'90001': {'mode': 'normal'}, '90002': {'mode': 'normal'}, '90003': {'mode': 'quiet'}},
        )
        attempts = []

        async def rejecting_send(ws_arg, kind, group, user, text):
            attempts.append((kind, group, user, text))
            if kind == 'private':
                raise OneBotActionRejected('send_private_msg', 1200, 'not friend')
            sent.append({'kind': kind, 'group': group, 'user': user, 'text': text})

        ext.send = rejecting_send

        # A) Earthquake personal care (M3.9 -> Tier 2 only)
        ext.earthquakes = SimpleNamespace(
            reports=AsyncMock(return_value=[{
                'id': 'eq-fb-1', 'dedup_ids': ['eq-fb-1'], 'time': '2026-12-30 16:50:00',
                'location': '黑龙江绥化市', 'magnitude': 3.9, 'depth': 10.0,
                'kind': 'earthquake_report', 'source': 'CENC official', 'age_seconds': 300,
            }]),
            warnings=AsyncMock(return_value=[]),
        )
        eq_count = await ext.poll_earthquakes_once(ws)
        self.assertEqual(eq_count, 2)  # 10001 fell back to 90001, 20002 delivered directly to 90002

        # 10001 tried private -> rejected -> fell back to 90001 with redacted text (no epicenter/province)
        m_master = next(m for m in sent if m['user'] == 10001)
        self.assertEqual((m_master['kind'], m_master['group']), ('group', 90001))
        self.assertNotIn('黑龙江', m_master['text'])
        self.assertNotIn('绥化', m_master['text'])

        # 20002 discovered known group 90002 via last_greet_by_group
        m_greet = next(m for m in sent if m['user'] == 20002)
        self.assertEqual((m_greet['kind'], m_greet['group']), ('group', 90002))

        # 20003 & 20004 rejected on private with NO unrelated/quiet group spam, recorded without retry loop
        self.assertFalse(any(m['user'] in {20003, 20004} for m in sent))
        self.assertIn('rejected_no_fallback:private', ext.earthquake_deliveries['20003:eq-fb-1'])
        self.assertIn('rejected_no_fallback:private', ext.earthquake_deliveries['20004:eq-fb-1'])
        # Second poll does not retry rejected records
        prev_attempts = len(attempts)
        self.assertEqual(await ext.poll_earthquakes_once(ws), 0)
        self.assertEqual(len(attempts), prev_attempts)

        # B) CMA weather alert delivery uses identical privacy-safe fallback
        sent.clear()
        ext.weather_alert_deliveries = {'_initialized': now.isoformat()}
        ext.china_alerts = ChinaWeatherAlerts(fetch=lambda _u: cma_payload)
        wx_count = await ext.poll_weather_alerts_once(ws)
        self.assertEqual(wx_count, 2)
        wx_master = next(m for m in sent if m['user'] == 10001)
        self.assertEqual((wx_master['kind'], wx_master['group']), ('group', 90001))
        self.assertNotIn('哈尔滨', wx_master['text'])
        self.assertIn('rejected_no_fallback:private', ext.weather_alert_deliveries['20003:hlj-fallback-1'])
        self.assertIn('rejected_no_fallback:private', ext.weather_alert_deliveries['20004:hlj-fallback-1'])
        # Repeat poll does not retry
        ext.china_alerts._cache = None
        self.assertEqual(await ext.poll_weather_alerts_once(ws), 0)

    async def test_unknown_timeout_receipt_never_falls_back_to_avoid_duplicate_sends(self):
        ext, ws, sent = self._make_extensions(
            regions={'10001': {'location': '黑龙江省哈尔滨市'}},
            people={'10001': {'last_group_id': 90001}},
            groups_prefs={'90001': {'mode': 'normal'}},
        )
        attempts = []

        async def timeout_send(ws_arg, kind, group, user, text):
            attempts.append((kind, group, user))
            raise asyncio.TimeoutError('receipt timeout')

        ext.send = timeout_send
        ext.earthquakes = SimpleNamespace(
            reports=AsyncMock(return_value=[{
                'id': 'eq-to-1', 'dedup_ids': ['eq-to-1'], 'time': '2026-12-30 16:55:00',
                'location': '黑龙江绥化市', 'magnitude': 3.9, 'depth': 10.0,
                'kind': 'earthquake_report', 'source': 'CENC official', 'age_seconds': 180,
            }]),
            warnings=AsyncMock(return_value=[]),
        )
        self.assertEqual(await ext.poll_earthquakes_once(ws), 0)
        # Must attempt private ONCE and NEVER fall back to group 90001 after uncertain TimeoutError
        self.assertEqual(attempts, [('private', 0, 10001)])
        self.assertIn('timeout_unknown:private', ext.earthquake_deliveries['10001:eq-to-1'])
        self.assertEqual(await ext.poll_earthquakes_once(ws), 0)
        self.assertEqual(len(attempts), 1)


if __name__ == '__main__':
    unittest.main()

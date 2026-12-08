import asyncio
import base64
import json
import sqlite3
import tempfile
import unittest
from datetime import date
from hashlib import sha256
from pathlib import Path
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, call as awaited_call, patch

from aiohttp import ClientConnectionResetError, WSMsgType
from aiohttp.test_utils import make_mocked_request

from call_context import HANDOFF_QUESTION, TOOLS, CallContext
from core_client import CoreClient
from db_backend import DEPARTMENTS, Database, create_backend, pin_hash
from iris_admin import migrate
from realtime_bridge import Ari, Call
from rtp import RtpSender
from config import settings
from sales import Catalog, address_key

SCHEMA = '''
CREATE TABLE customers (id TEXT PRIMARY KEY, phone_e164 TEXT, full_name TEXT, city TEXT,
    address TEXT, customer_status TEXT, is_test INTEGER);
CREATE TABLE tariffs (id INTEGER PRIMARY KEY, name TEXT, speed_mbps INTEGER, monthly_fee_rub INTEGER);
CREATE TABLE customer_services (id INTEGER PRIMARY KEY, tariff_id INTEGER, customer_id TEXT,
    service_status TEXT, line_status TEXT);
CREATE TABLE account_balances (customer_id TEXT PRIMARY KEY, balance_rub INTEGER, debt_rub INTEGER, last_payment_at TEXT);
CREATE TABLE incidents (id TEXT PRIMARY KEY, title TEXT, status TEXT, eta TEXT, description TEXT, is_test INTEGER, started_at TEXT);
CREATE TABLE support_tickets (id TEXT PRIMARY KEY, customer_id TEXT, category TEXT, description TEXT, status TEXT, created_at TEXT);
INSERT INTO customers VALUES ('a','+70000000001','Тестовый абонент','Город','Дом 1','active',1);
INSERT INTO account_balances VALUES ('a',123,0,NULL);
'''


class BackendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'test.db'
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(SCHEMA)
        Database(self.path).initialize()
        with closing(sqlite3.connect(self.path)) as db, db:
            salt = 'ab' * 16
            db.execute('INSERT INTO iris_verification VALUES (?,?,?,0,0)', ('a', salt, pin_hash('123456', salt)))
        self.app = create_backend(self.path)

    async def call(self, action, identity='a' * 32, **body):
        request = make_mocked_request('POST', f'/internal/voice/{action}', app=self.app)
        request._match_info = await self.app.router.resolve(request)
        request.json = AsyncMock(return_value={'call_id': identity, **body})
        response = await request.match_info.handler(request)
        self.assertEqual(response.status, 200)
        return json.loads(response.text)

    async def test_pin_is_scoped_and_lookup_does_not_return_private_fields(self):
        found = await self.call('start', phone='+70000000001')
        self.assertEqual(found, {'status': 'found', 'can_verify': True})
        other = 'b' * 32
        await self.call('start', other, phone='+70000000001')
        self.assertEqual((await self.call('balance'))['status'], 'verification_required')
        self.assertEqual((await self.call('verify', pin='123456'))['status'], 'verified')
        self.assertEqual((await self.call('balance'))['data']['balance_rub'], 123)
        self.assertEqual((await self.call('balance', other))['status'], 'verification_required')
        await self.call('revoke')
        self.assertEqual((await self.call('balance'))['status'], 'verification_required')

    async def test_demo_caller_lookup_provides_name_and_balance_without_pin(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('ALTER TABLE customers ADD COLUMN first_name TEXT')
            db.execute('ALTER TABLE customers ADD COLUMN contract_number TEXT')
            db.execute('ALTER TABLE customers ADD COLUMN email TEXT')
            db.execute("UPDATE customers SET first_name='Анна', contract_number='DEMO-1', email='anna@example.test'")
            db.execute('DELETE FROM iris_verification')

        found = await self.call('start', phone='8 (000) 000-00-01', use_caller_phone=True)
        self.assertEqual(found, {'status': 'found', 'can_verify': False, 'first_name': 'Анна',
                                 'service_address': 'Город, Дом 1'})
        self.assertEqual((await self.call('balance'))['data']['balance_rub'], 123)
        context = CallContext(None, None)
        context.request = AsyncMock(side_effect=[found, {'status': 'unknown', 'can_verify': False}])
        status = await context.lookup()
        self.assertEqual(context.greeting_question(status), 'Анна, чем я могу вам помочь?')
        self.assertIn('Карточка найдена по входящему номеру', context.context_message(status))
        self.assertEqual(context.greeting_question(await context.lookup()), 'Чем я могу вам помочь?')

    async def test_crm_name_is_available_when_local_session_lookup_fails(self):
        core = AsyncMock()
        core.lookup_caller.return_value = {'status': 'found', 'can_verify': False, 'first_name': 'Анна'}
        context = CallContext(None, '+70000000042', core)
        context.request = AsyncMock(return_value={'status': 'backend_unavailable'})

        status = await context.lookup()

        core.lookup_caller.assert_awaited_once_with('+70000000042')
        self.assertEqual(context.greeting_question(status), 'Анна, чем я могу вам помочь?')

    async def test_guest_ticket_requires_current_spoken_summary_and_is_idempotent(self):
        await self.call('start')
        values = dict(department='sales', category='tariff', description='Подключение интернета по новому адресу', card={})
        first = await self.call('prepare_ticket', **values)
        await self.call('mark_spoken', version=first['version'])
        second = await self.call('prepare_ticket', **values)
        consent = {'item_id': 'speech-1', 'text': 'Да, всё верно'}
        self.assertEqual((await self.call('confirm_ticket', version=first['version'], consent=consent))['status'], 'confirmation_required')
        await self.call('mark_spoken', version=second['version'])
        one, two = await asyncio.gather(*(self.call('confirm_ticket', version=second['version'], consent=consent) for _ in range(2)))
        self.assertEqual(one, two)
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute('SELECT customer_id,department,status FROM iris_requests').fetchall(), [(None, 'sales', 'queued')])

    async def test_handoff_keeps_actual_checks_and_unresolved_questions(self):
        await self.call('start', phone='+70000000001')
        await self.call('balance')
        await self.call('verify', pin='123456')
        await self.call('incidents')
        address = 'Санкт-Петербург, ул. Модельная, д. 12'
        draft = await self.call('prepare_ticket', department='technical_support', category='connection_check',
                                description='Интернет пропал на всех устройствах.', card={
            'address': address,
            'actions_taken': ['Абонент проверил питание роутера.'],
            'unresolved_questions': ['Проверить состояние линии.', 'Уточнить цвет индикатора LOS.'],
        })
        await self.call('mark_spoken', version=draft['version'])
        confirmation = {'item_id': 'speech-1', 'text': 'Да, передавайте'}
        saved = await self.call('confirm_ticket', version=draft['version'], consent=confirmation)
        card = saved['draft']
        self.assertEqual([fact['text'] for fact in card['verified_facts']],
                         ['По адресу нет зарегистрированных активных аварий.'])
        self.assertEqual(card['actions_taken'], ['Абонент проверил питание роутера.'])
        self.assertEqual(card['open_question'], 'Проверить состояние линии.')
        self.assertEqual(card['unresolved_questions'], ['Уточнить цвет индикатора LOS.'])
        core = CoreClient(None, 'http://127.0.0.1:8000', 'test-token')
        core.post = AsyncMock(side_effect=[{'id': 1, 'created_at': '2026-11-28T20:00:00Z'}, {}])
        await core.save_ticket('call_1', saved, card, confirmation['item_id'], confirmation['text'])
        handoff = core.post.await_args.args[2]['handoff']
        self.assertIn(address, handoff['customer_report'])
        self.assertNotIn(address, handoff['summary'])
        for key in ('verified_facts', 'actions_taken', 'open_question'):
            self.assertEqual(handoff[key], card[key])

    async def test_department_routes_match_tools_and_backend(self):
        prepare = next(tool for tool in TOOLS if tool['name'] == 'prepare_ticket')
        self.assertEqual(list(DEPARTMENTS), ['sales', 'technical_support', 'critical_issues'])
        self.assertEqual(prepare['parameters']['properties']['department']['enum'], list(DEPARTMENTS))
        self.assertEqual(set(settings.department_endpoints), set(DEPARTMENTS))
        await self.call('start')
        for department, category, description in (
            ('sales', 'tariff', 'Хочу подключить интернет'),
            ('technical_support', 'connection_check', 'Сегодня перестал работать Wi-Fi'),
            ('critical_issues', 'complaint', 'Третье обращение по длительному сбою'),
            ('critical_issues', 'billing', 'Спорное списание после двух обращений'),
        ):
            result = await self.call('prepare_ticket', department=department, category=category,
                                     description=description, card={})
            self.assertEqual((result['status'], result['department']), ('draft', department))
        for department in ('billing', 'complaints', 'connection'):
            result = await self.call('prepare_ticket', department=department, category='billing',
                                     description='Вопрос о списании', card={})
            self.assertEqual(result['status'], 'invalid_draft')

    def test_migrate_preserves_requests_and_backs_up_legacy_department_values(self):
        old_departments = ['connection', 'billing', 'complaints', 'technical_support', 'sales']
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executemany('INSERT INTO iris_requests VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)', (
                (str(i), str(i), department, 'billing', 'Детали', '{}', '{}', 'queued', 'today', 'today')
                for i, department in enumerate(old_departments)
            ))
        with patch('builtins.print'):
            migrate(Database(self.path), self.path)
            migrate(Database(self.path), self.path)
        backup, = self.path.parent.glob('test.db.backup-*')
        with closing(sqlite3.connect(backup)) as db, db:
            self.assertEqual([row[0] for row in db.execute('SELECT department FROM iris_requests ORDER BY id')], old_departments)
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute('SELECT department,category,status FROM iris_requests ORDER BY id').fetchall(), [
                (department, 'billing', 'queued') for department in
                ('sales', 'critical_issues', 'critical_issues', 'technical_support', 'sales')
            ])

    async def test_natural_consent_and_transient_failure(self):
        context = CallContext(None, None)
        context.version = 2
        context.prompt_epoch = 4
        context.request = AsyncMock(side_effect=[{'status': 'backend_unavailable'},
                                                 {'status': 'saved', 'ticket_id': 'IRIS-TEST', 'department': 'sales'}])
        call = {'name': 'confirm_ticket', 'call_id': 'a'}
        for text in ('Да, но пока не передавайте', 'Нет'):
            self.assertEqual((await context.run_tool(call, 5, 'u', text, None))['status'], 'confirmation_required')
        self.assertEqual((await context.run_tool(call, 5, 'u', 'Да, всё верно', None))['status'], 'backend_unavailable')
        self.assertEqual((await context.run_tool(call, 5, 'u', 'Да, всё верно', None))['status'], 'saved')


class SalesTests(unittest.TestCase):
    def test_catalog_uses_current_coverage_and_regular_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'coverage.json'
            catalog_path = Path(directory) / 'catalog.json'
            address = 'Санкт-Петербург, Тестовая 10'
            path.write_text(json.dumps({'verified_on': date.today().isoformat(), 'addresses': {address_key(address): {
                'status': 'available', 'tariff_codes': ['standard']}}}))
            catalog_path.write_text(json.dumps({'verified_on': date.today().isoformat(), 'offers': [
                {'code': 'standard', 'segment': 'apartment', 'speed_mbps': 200, 'monthly_rub': 800},
                {'code': 'promotion', 'segment': 'apartment', 'speed_mbps': 500, 'monthly_rub': None, 'promo_monthly_rub': 300}]}))
            args = dict(address=address, segment='apartment', budget_rub=900, users=2, devices=5, activities=['work'])
            self.assertEqual(Catalog(catalog_path, path).query('recommend_tariff', args)['offer']['code'], 'standard')
            self.assertEqual(Catalog(catalog_path).query('recommend_tariff', args)['status'], 'conditional')
            preliminary = Catalog(catalog_path, path).query('recommend_tariff', {
                'segment': 'apartment', 'activities': ['work'],
            })
            self.assertEqual((preliminary['status'], preliminary['offer']['code']), ('conditional', 'standard'))
            self.assertNotIn('бюджет', preliminary['reason'])
            self.assertEqual(Catalog(catalog_path).query('recommend_tariff', {**args, 'budget_rub': 600})['status'], 'no_match')

    def test_catalog_reports_missing_preferences_and_invalid_data(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'catalog.json'
            catalog = Catalog(path)
            data = {'verified_on': date.today().isoformat(), 'offers': []}
            path.write_text(json.dumps(data))
            args = {'address': 'Санкт-Петербург, Тестовая 10', 'segment': 'apartment',
                    'budget_rub': 900, 'users': True, 'activities': ['work']}
            self.assertEqual(catalog.query('recommend_tariff', args),
                             {'status': 'needs_preferences', 'fields': ['users']})
            data['offers'] = [{'code': 'invalid', 'segment': 'apartment', 'speed_mbps': 100, 'monthly_rub': '800'}]
            path.write_text(json.dumps(data))
            self.assertEqual(catalog.query('get_tariffs', {}), {'status': 'catalog_unavailable'})


class SalesContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_sales_card_drops_a_recommendation_superseded_by_new_inputs_or_coverage(self):
        address = 'Санкт-Петербург, Тестовая 10'
        recommendation = {'status': 'recommended', 'availability': 'available', 'offer': {'code': 'standard'}}
        for tool, args, outcome in (
            ('recommend_tariff', {'address': address}, {'status': 'needs_preferences', 'fields': ['users']}),
            ('check_connection_availability', {'address': address}, {'status': 'available', 'tariff_codes': ['other']}),
            ('check_connection_availability', {'address': 'Санкт-Петербург, Тестовая 12'},
             {'status': 'available', 'tariff_codes': ['standard']}),
        ):
            with self.subTest(tool=tool, args=args):
                context = CallContext(None, None)
                async def request(action, **payload):
                    if action == 'clear_address_checks':
                        return {'status': 'cleared'}
                    return next(results)

                results = iter([recommendation, outcome, {'status': 'invalid_draft'}])
                context.request = AsyncMock(side_effect=request)
                await context.handle_tool('recommend_tariff', {'address': address}, 1, 'first', '', None)
                self.assertEqual(context.sales['recommendation'], recommendation)
                await context.handle_tool(tool, args, 2, 'second', '', None)
                await context.handle_tool('prepare_ticket', {'department': 'sales'}, 2, 'second', '', None)
                self.assertNotIn('recommendation', context.request.await_args.kwargs['card'])


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_session_preserves_studio_prompt_and_adds_call_rules(self):
        call = Call(SimpleNamespace(backend=None, core=None), 'fixture', None)
        studio_prompt = 'Говори коротко. В приветствии спроси номер договора.'
        call.context.greeting_name = 'Анна'
        call.send_ws = AsyncMock()
        call.wait_for_session = AsyncMock(side_effect=[{'instructions': studio_prompt}, {
            'audio': {'output': {'voice': 'vera', 'role': 'casual'}},
        }])

        await call.setup_session('found')

        studio, greeting = [sent.args[0]['session'] for sent in call.send_ws.await_args_list]
        self.assertEqual(studio['prompt']['id'], settings.yc_prompt_id)
        self.assertEqual(studio['prompt']['variables'], {'greeting_question': 'Анна, чем я могу вам помочь?'})
        self.assertNotIn('turn_detection', studio['audio']['input'])
        self.assertEqual(greeting, {
            'type': 'realtime', 'tools': [],
            'instructions': 'Произнеси только эту реплику дословно. «Здравствуйте! Вы позвонили в SkyNet. Анна, чем я могу вам помочь?»',
        })
        self.assertIn(studio_prompt, call.conversation_session['instructions'])
        self.assertIn('Внутреннее состояние поиска карточки: found.', call.conversation_session['instructions'])
        self.assertEqual(call.conversation_session['tools'], TOOLS)
        self.assertTrue(call.use_handoff_clips)
        call.wait_for_session.assert_awaited_with(greeting['instructions'])

    async def test_recovered_session_reloads_studio_and_restores_conversation_after_ack(self):
        call = Call(SimpleNamespace(backend=None, core=None), 'fixture', None)
        call.context.greeting_name = 'Анна'
        call.send_ws = AsyncMock()
        studio_prompt = 'Отвечай коротко и спокойно.'
        waiting_for_ack = asyncio.Event()
        acknowledge = asyncio.Event()

        async def wait_for_session(instructions=None):
            if instructions is None:
                return {'instructions': studio_prompt}
            waiting_for_ack.set()
            await acknowledge.wait()
            return {'instructions': instructions}

        call.wait_for_session = AsyncMock(side_effect=wait_for_session)
        setup = asyncio.create_task(call.setup_session('found', recovering=True))
        try:
            await asyncio.wait_for(waiting_for_ack.wait(), timeout=1)
            self.assertFalse(call.conversation_ready.is_set())
            updates = [sent.args[0] for sent in call.send_ws.await_args_list]
            self.assertEqual([update['type'] for update in updates], ['session.update', 'session.update'])
            studio, conversation = [update['session'] for update in updates]
            self.assertEqual(studio['prompt']['id'], settings.yc_prompt_id)
            self.assertEqual(studio['prompt']['variables'], {'greeting_question': 'Анна, чем я могу вам помочь?'})
            self.assertEqual(studio['tools'], TOOLS)
            self.assertEqual(conversation, call.conversation_session)
            self.assertEqual(conversation['tools'], TOOLS)
            self.assertIn(studio_prompt, conversation['instructions'])
            self.assertIn('Внутреннее состояние поиска карточки: found.', conversation['instructions'])
            self.assertNotIn('Здравствуйте! Вы позвонили в SkyNet.', conversation['instructions'])
            self.assertEqual(call.wait_for_session.await_args_list, [awaited_call(), awaited_call(conversation['instructions'])])
            acknowledge.set()
            await asyncio.wait_for(setup, timeout=1)
            self.assertTrue(call.conversation_ready.is_set())
        finally:
            setup.cancel()
            await asyncio.gather(setup, return_exceptions=True)

    async def test_greeting_restores_conversation_before_forwarding_queued_caller_audio(self):
        call = Call(SimpleNamespace(backend=None, core=None, rest=AsyncMock()), 'fixture', None)
        call.bridge_id = 'bridge'
        call.proto = SimpleNamespace(queue=asyncio.Queue())
        call.proto.queue.put_nowait(RtpSender().packet(call.silence))
        restored = asyncio.Event()
        audio_forwarded = asyncio.Event()
        events = asyncio.Queue()

        async def send(event):
            if event['type'] == 'session.update' and event['session'] is call.conversation_session:
                restored.set()
            elif event['type'] == 'input_audio_buffer.append':
                audio_forwarded.set()

        async def messages():
            while True:
                yield SimpleNamespace(type=WSMsgType.TEXT, data=json.dumps(await events.get()))

        call.send_ws = AsyncMock(side_effect=send)
        call.wait_for_session = AsyncMock(side_effect=[{'instructions': 'Говори коротко.'}, {}])
        call.ws = messages()
        await call.setup_session('unknown')
        greeting = call.send_ws.await_args.args[0]['session']['instructions']
        self.assertIn('Вы позвонили в SkyNet. Чем я могу вам помочь?', greeting)
        uplink = asyncio.create_task(call.to_yandex())
        downlink = asyncio.create_task(call.from_yandex())
        try:
            async with asyncio.timeout(1):
                await call.attach()
                self.assertEqual(call.send_ws.await_args.args[0], {'type': 'response.create'})
                events.put_nowait({'type': 'response.created', 'response': {'id': 'greeting'}})
                await restored.wait()
                self.assertFalse(audio_forwarded.is_set())
                events.put_nowait({'type': 'session.updated', 'session': call.conversation_session})
                await audio_forwarded.wait()
                events.put_nowait({'type': 'input_audio_buffer.speech_started', 'item_id': 'caller'})
                while call.active_response_id is not None:
                    await asyncio.sleep(0)
                self.assertEqual(call.send_ws.await_args.args[0], {
                    'type': 'response.cancel', 'response_id': 'greeting',
                })
        finally:
            for task in (uplink, downlink):
                task.cancel()
            await asyncio.gather(uplink, downlink, return_exceptions=True)

    async def test_stale_audio_is_dropped_and_interrupt_truncates_played_audio(self):
        call = Call(SimpleNamespace(backend=None, core=None), 'fixture', None)
        call.send_ws = AsyncMock()
        call.active_response_id = 'current'
        call.current_epoch = 0
        payload = base64.b64encode(bytes(640)).decode()
        call.buffer_audio({'response_id': 'stale', 'item_id': 'old', 'delta': payload})
        self.assertEqual(len(call.outbuf), 0)
        call.buffer_audio({'response_id': 'current', 'item_id': 'valid', 'delta': payload})
        call.played_bytes = 160
        await call.on_speech({'item_id': 'user'})
        self.assertEqual(len(call.outbuf), 0)
        self.assertEqual(call.send_ws.await_args_list[-1].args[0], {'type': 'conversation.item.truncate', 'item_id': 'valid', 'content_index': 0, 'audio_end_ms': 20})

    async def test_yandex_socket_reset_preserves_call_and_resumes_audio(self):
        class Socket:
            def __init__(self):
                self.closed = False
                self.close_code = None
                self.error = None
                self.events = asyncio.Queue()
                self.send_json = AsyncMock()
                self.close = AsyncMock(side_effect=self.mark_closed)

            async def mark_closed(self):
                self.closed = True

            def exception(self):
                return self.error

            async def __aiter__(self):
                while (event := await self.events.get()) is not None:
                    yield SimpleNamespace(type=WSMsgType.TEXT, data=json.dumps(event))

        for direction in ('read', 'write'):
            with self.subTest(direction=direction):
                ari = SimpleNamespace(backend=None, core=None, rest=AsyncMock())
                call = Call(ari, 'fixture', '+70000000042')
                call.bridge_id = 'asterisk-bridge'
                call.media_attached = True
                call.proto = SimpleNamespace(queue=asyncio.Queue())
                call.conversation_ready.set()
                context = call.context
                context.saved = {'ticket_id': 'saved'}
                sender = call.sender
                original, replacement = Socket(), Socket()
                call.ws = original
                audio_resumed = asyncio.Event()
                received_response = asyncio.Event()

                async def connect():
                    call.ws = replacement
                    return replacement

                async def setup(caller_context, *, recovering=False):
                    self.assertEqual(caller_context, 'found')
                    self.assertTrue(recovering)
                    call.conversation_ready.set()

                async def send(event):
                    if event['type'] == 'response.create':
                        received_response.set()
                    elif event['type'] == 'input_audio_buffer.append':
                        audio_resumed.set()

                call.connect_yandex = AsyncMock(side_effect=connect)
                call.setup_session = AsyncMock(side_effect=setup)
                replacement.send_json.side_effect = send
                call.active_response_id = 'stale-response'
                call.outbuf.extend(call.silence)
                call.context.prompt_epoch = call.epoch

                async def mark_old_prompt():
                    await asyncio.Future()

                old_prompt = asyncio.create_task(mark_old_prompt())
                call.prompt_task = old_prompt
                if direction == 'read':
                    original.close_code = 1006
                    original.error = ClientConnectionResetError('injected read reset')
                    original.events.put_nowait(None)
                else:
                    original.send_json.side_effect = ClientConnectionResetError('injected write reset')
                    call.proto.queue.put_nowait(RtpSender().packet(call.silence))

                task = asyncio.create_task(call.run_yandex('found'))
                try:
                    async with asyncio.timeout(5):
                        await received_response.wait()
                        call.proto.queue.put_nowait(RtpSender().packet(call.silence))
                        await audio_resumed.wait()
                    call.connect_yandex.assert_awaited_once()
                    call.setup_session.assert_awaited_once_with('found', recovering=True)
                    self.assertTrue(original.closed)
                    self.assertIs(call.sender, sender)
                    self.assertIs(call.context, context)
                    self.assertEqual(call.context.saved, {'ticket_id': 'saved'})
                    self.assertEqual(call.bridge_id, 'asterisk-bridge')
                    self.assertTrue(call.media_attached)
                    self.assertFalse(call.stopping.is_set())
                    self.assertTrue(old_prompt.cancelled())
                    self.assertIsNone(call.context.prompt_epoch)
                    ari.rest.assert_not_awaited()
                finally:
                    task.cancel()
                    old_prompt.cancel()
                    await asyncio.gather(task, old_prompt, return_exceptions=True)

    async def test_yandex_closure_after_operator_transfer_does_not_reconnect(self):
        call = Call(SimpleNamespace(backend=None, core=None), 'fixture', None)
        finished_uplink = asyncio.Event()

        async def uplink():
            try:
                await asyncio.Future()
            finally:
                finished_uplink.set()

        async def downlink():
            await asyncio.sleep(0)
            call.transferred = True

        call.ws = SimpleNamespace(closed=True, close=AsyncMock(), exception=lambda: None)
        call.to_yandex = uplink
        call.from_yandex = downlink
        call.connect_yandex = AsyncMock()

        await asyncio.wait_for(call.run_yandex('unknown'), timeout=1)

        self.assertTrue(finished_uplink.is_set())
        call.connect_yandex.assert_not_awaited()

    async def test_excess_audio_does_not_end_call_or_mark_summary_as_played(self):
        call = Call(SimpleNamespace(backend=None, core=None), 'fixture', None)
        call.active_response_id = 'response'
        call.current_epoch = 0
        call.context.version = 1
        call.context.summary = 'нет интернета'
        call.summary_response = ('response', 1)
        call.output_transcript = 'Нет интернета. Передать обращение специалисту?'
        payload = base64.b64encode(bytes(640)).decode()
        call.retry_ticket_summary = AsyncMock()
        with patch('realtime_bridge.MAX_PLAYBACK_BYTES', 160):
            call.buffer_audio({'response_id': 'response', 'item_id': 'item', 'delta': payload})
            call.buffer_audio({'response_id': 'response', 'item_id': 'item', 'delta': payload})
        call.on_response_done({'id': 'response', 'status': 'completed'})
        self.assertEqual(len(call.outbuf), 0)
        self.assertTrue(call.audio_clipped)
        self.assertIsNone(call.pending_prompt)
        await asyncio.gather(*call.tool_tasks)

    async def test_alternate_consent_question_requires_the_matching_summary(self):
        for spoken, expected in (
            ('Нет интернета. Могу ли я направить вашу заявку оператору? Пожалуйста, оставайтесь на линии.', (0, 1)),
            ('Нет интернета. Можно передать вашу заявку в техподдержку?', (0, 1)),
            ('Роутер отключён. Можно передать заявку оператору?', None),
            ('Я уже передала информацию оператору. Нет интернета. Передать обращение специалисту?', None),
            ('Нет интернета. Я обещаю передать заявку специалисту.', None),
        ):
            with self.subTest(spoken=spoken):
                call = Call(SimpleNamespace(backend=None, core=None), 'fixture', None)
                call.context.version = 1
                call.context.summary = 'нет интернета'
                call.active_response_id = call.audio_response_id = 'response'
                call.current_epoch = 0
                call.summary_response = ('response', 1)
                call.output_transcript = spoken
                call.outbuf.extend(call.silence)
                call.retry_ticket_summary = AsyncMock()

                call.on_response_done({'id': 'response', 'status': 'completed'})
                await asyncio.gather(*call.tool_tasks)

                self.assertEqual(call.pending_prompt, expected)
                self.assertEqual(bool(call.outbuf), expected is not None)
                self.assertIsNone(call.context.prompt_epoch)

    async def test_summary_missing_consent_question_is_repeated_once(self):
        call = Call(SimpleNamespace(backend=None, core=None), 'fixture', None)
        call.send_ws = AsyncMock()
        call.context.version = 1
        call.context.summary = 'нет интернета'
        call.context.summary_text = 'Нет интернета.'
        call.current_epoch = 0
        call.output_transcript = 'Нет интернета. Оставайтесь на линии.'
        for response_id in ('first-response', 'second-response'):
            call.active_response_id = call.audio_response_id = response_id
            call.summary_response = (response_id, 1)
            call.on_response_done({'id': response_id, 'status': 'completed'})
            await asyncio.gather(*call.tool_tasks)

        instruction, response = [sent.args[0] for sent in call.send_ws.await_args_list]
        self.assertIn('Нет интернета. Передать обращение специалисту?', instruction['item']['content'][0]['text'])
        self.assertEqual(response, {'type': 'response.create'})
        self.assertIsNone(call.pending_prompt)
        self.assertIsNone(call.context.prompt_epoch)

    async def test_consent_waits_for_transcription(self):
        call = Call(SimpleNamespace(backend=None, core=None), 'fixture', None)
        call.send_ws = AsyncMock()
        call.context.run_tool = AsyncMock(return_value={'status': 'saved'})
        transcription = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(call.finish_tools([{'name': 'confirm_ticket', 'call_id': 'tool'}], 0, 'speech', transcription))
        await asyncio.sleep(0)
        call.context.run_tool.assert_not_called()
        transcription.set_result('Да, всё верно')
        await task
        self.assertEqual(call.context.run_tool.await_args.args[3], 'Да, всё верно')

    async def test_core_registration_does_not_delay_audio_or_cleanup(self):
        release = asyncio.Event()
        attached = asyncio.Event()
        closed = asyncio.Event()

        async def report(provider_id, phone, connected, finished, *, active, ticket_task, deferred_finish):
            self.assertEqual((provider_id, phone), ('asterisk:fixture', '+70000000001'))
            self.assertFalse(deferred_finish)
            await release.wait()
            self.assertTrue(await connected)
            self.assertEqual(await finished, 'completed')

        async def attach(call):
            call.media_attached = True
            attached.set()

        core = SimpleNamespace(report_call=AsyncMock(side_effect=report))
        ari = Ari(None, None, core)
        ari.safe_delete = AsyncMock()
        async def close(call):
            ari.safe_delete.assert_awaited_once_with('/channels/fixture')
            closed.set()

        channel = {'id': 'fixture', 'caller': {'number': '+70000000001'}}
        with patch.object(Call, 'start', AsyncMock()), patch.object(Call, 'attach', attach), patch.object(Call, 'close', close):
            await ari.on_event({'type': 'StasisStart', 'channel': channel})
            job = ari.jobs['fixture']
            try:
                await asyncio.wait_for(attached.wait(), timeout=1)
                await ari.on_event({'type': 'StasisEnd', 'channel': channel})
                await asyncio.wait_for(closed.wait(), timeout=1)
                self.assertNotIn('fixture', ari.calls)
                self.assertFalse(job.done())
            finally:
                release.set()
                await asyncio.wait_for(job, timeout=1)
        core.report_call.assert_awaited_once()

    async def test_reconciliation_only_finishes_asterisk_calls_missing_from_inventory_and_local_jobs(self):
        def call_id(channel):
            return 'call_' + sha256(f'asterisk:{channel}'.encode()).hexdigest()

        stale = [call_id(f'stale-{index}') for index in range(101)]
        core = SimpleNamespace(
            list_live_asterisk_calls=AsyncMock(return_value={'call_ids': [
                call_id('active-in-asterisk'), call_id('finishing'), *stale,
            ]}),
            reconcile_calls=AsyncMock(),
        )
        ari = Ari(None, None, core)
        ari.jobs['finishing'] = asyncio.get_running_loop().create_future()

        async def inventory(method, path):
            core.list_live_asterisk_calls.assert_awaited_once()
            self.assertEqual((method, path), ('GET', '/channels'))
            return [{'id': 'active-in-asterisk'}]

        ari.rest = AsyncMock(side_effect=inventory)
        await ari.reconcile_calls()
        self.assertEqual([entry.args[0] for entry in core.reconcile_calls.await_args_list], [stale[:100], stale[100:]])

        core.reconcile_calls.reset_mock()
        for inventory_reply in ({'error': 'unavailable'}, [{}]):
            ari.rest = AsyncMock(return_value=inventory_reply)
            await ari.reconcile_calls()
        core.reconcile_calls.assert_not_awaited()

    async def test_disconnect_drains_a_job_already_reporting_its_finish(self):
        reporting = asyncio.Event()
        release = asyncio.Event()

        async def report(provider_id, phone, connected, finished, **kwargs):
            self.assertFalse(await connected)
            self.assertEqual(await finished, 'abandoned')
            reporting.set()
            await release.wait()

        ari = Ari(None, None, SimpleNamespace(report_call=AsyncMock(side_effect=report)))
        ari.safe_delete = AsyncMock()
        channel = {'id': 'fixture'}
        with patch.object(Call, 'close', AsyncMock()):
            await ari.on_event({'type': 'StasisStart', 'channel': channel})
            job = ari.jobs['fixture']
            ari.calls['fixture'].stopping.set()
            await asyncio.wait_for(reporting.wait(), timeout=1)
            disconnect = asyncio.create_task(ari.disconnect())
            try:
                await asyncio.sleep(0)
                self.assertFalse(job.cancelled())
                self.assertFalse(disconnect.done())
            finally:
                release.set()
                await asyncio.wait_for(disconnect, timeout=1)
        self.assertEqual(ari.jobs, {})
        ari.safe_delete.assert_awaited_once_with('/channels/fixture')

    async def test_browser_disconnect_stops_transferred_call_before_closing_media(self):
        ari = SimpleNamespace(
            backend=None, core=SimpleNamespace(assignment_result=AsyncMock(return_value={'state': 'connected'})),
            rest=AsyncMock(),
        )
        call = Call(ari, 'fixture', None)
        call.context.saved = {'ticket_id': 'ticket'}
        call.advance_transfer = AsyncMock()
        call.ws = SimpleNamespace(close=AsyncMock())
        connected = asyncio.Event()
        ended = asyncio.Event()

        async def receive():
            await connected.wait()
            ended.set()

        async def close():
            self.assertTrue(call.stopping.is_set())

        media = SimpleNamespace(
            channel_id='browser', ended=ended, open_rtp=AsyncMock(), from_browser=receive,
            to_browser=AsyncMock(side_effect=ended.wait), close=AsyncMock(side_effect=close),
            ws=SimpleNamespace(send_json=AsyncMock(side_effect=lambda _: connected.set())),
        )
        await asyncio.wait_for(call.accept_browser_operator('call-fixture', 'assignment', media), timeout=1)
        self.assertTrue(call.transferred)
        media.close.assert_awaited_once()

    async def test_core_retries_connected_at_finish_without_changing_call_outcome(self):
        client = CoreClient(None, 'http://127.0.0.1:8000', 'test-token')
        client.post = AsyncMock(side_effect=[{'id': 'call_1'}, None, {'status': 'active'}, {}])
        loop = asyncio.get_running_loop()
        connected, finished = loop.create_future(), loop.create_future()
        connected.set_result(True)
        finished.set_result('completed')

        await client.report_call('asterisk:fixture', None, connected, finished)

        self.assertEqual([args.args[0] for args in client.post.await_args_list],
                         ['start', 'connected', 'connected', 'finish'])
        self.assertEqual(client.post.await_args.args[2], {'status': 'completed', 'outcome': 'unknown'})

    async def test_generic_handoff_reuses_issue_and_asks_only_one_short_question(self):
        call = Call(SimpleNamespace(backend=None, core=None), 'fixture', None)
        call.send_ws = AsyncMock()
        call.context.request = AsyncMock(return_value={
            'status': 'draft', 'version': 1, 'department': 'technical_support',
            'description': 'Вы сообщили, что интернет пропал на всех устройствах.',
        })
        call.last_issue = 'Интернет пропал на всех устройствах'
        call.recent_dialog.extend([
            ('customer', 'В прошлом звонке горел зелёный индикатор.'),
            ('customer', call.last_issue),
            ('assistant', 'Какой индикатор горит сейчас?'),
            ('customer', 'ЛОС красный, с утра.'),
        ])
        transcript = asyncio.get_running_loop().create_future()
        transcript.set_result('Переведи меня на оператора')
        call.epoch = 1
        await call.complete_ticket_turn(1, 'request', transcript)
        self.assertTrue(call.connect_operator)
        self.assertEqual(call.awaiting_summary, (1, 1))
        draft = call.context.request.await_args.kwargs
        self.assertEqual(draft['description'], 'Интернет пропал на всех устройствах. ЛОС красный, с утра.')
        self.assertEqual(draft['spoken_description'], 'Вы сообщили, что интернет пропал на всех устройствах.')
        prompt = call.send_ws.await_args_list[0].args[0]['item']['content'][0]['text']
        self.assertIn(HANDOFF_QUESTION, prompt)
        self.assertNotIn('интернет пропал', prompt)

        consent = asyncio.get_running_loop().create_future()
        consent.set_result('Да, передавайте')
        call.epoch = 2
        call.confirm_ticket = AsyncMock(return_value={'status': 'saved'})
        call.context.saved = None
        await call.complete_ticket_turn(2, 'consent', consent)
        call.confirm_ticket.assert_not_awaited()

    async def test_bridge_confirms_and_enqueues_when_model_tries_to_redraft(self):
        call = Call(SimpleNamespace(backend=None, core=None), 'fixture', None)
        call.epoch = 1
        call.connect_operator = True
        call.context.version = 1
        call.send_ws = AsyncMock()
        marker_release = asyncio.Event()
        mark_started = asyncio.Event()
        saved = {'status': 'saved', 'ticket_id': 'IRIS-1', 'department': 'technical_support'}

        async def backend(action, **kwargs):
            if action == 'mark_spoken':
                mark_started.set()
                await marker_release.wait()
                return {'status': 'spoken'}
            self.assertEqual(action, 'confirm_ticket')
            self.assertEqual(kwargs['consent'], {'item_id': 'speech', 'text': 'Да'})
            return saved

        call.context.request = AsyncMock(side_effect=backend)
        call.transfer = AsyncMock(return_value={'status': 'waiting_for_operator'})
        call.prompt_task = asyncio.create_task(call.mark_summary_spoken(1, 1))
        await mark_started.wait()
        await call.on_speech({'item_id': 'speech'})
        call.transcript.set_result('Да')
        task = asyncio.create_task(call.finish_tools(
            [{'name': 'prepare_ticket', 'call_id': 'tool'}], 2, 'speech', call.transcript,
        ))
        await asyncio.sleep(0)
        call.transfer.assert_not_awaited()
        marker_release.set()
        await task
        call.transfer.assert_awaited_once_with(saved)
        prompt = call.send_ws.await_args_list[-2].args[0]['item']['content'][0]['text']
        self.assertIn('Звонок в очереди', prompt)
        self.assertNotIn(HANDOFF_QUESTION, prompt)

    async def test_handoff_audio_requires_the_expected_status(self):
        call = Call(SimpleNamespace(backend=None, core=None), 'fixture', None)
        call.send_ws = AsyncMock()
        call.active_response_id = call.audio_response_id = 'handoff'
        call.current_epoch = 0
        message = 'Обращение сохранено. Звонок в очереди к специалисту. Оставайтесь на линии.'
        call.handoff_response = ('handoff', message)
        self.assertTrue(call.hold_audio('handoff'))
        call.outbuf.extend(call.silence)
        call.output_transcript = 'Я уже перевела вас на оператора.'
        call.on_response_done({'id': 'handoff', 'status': 'completed'})
        await asyncio.gather(*call.tool_tasks)
        self.assertFalse(call.outbuf)
        self.assertEqual(call.awaiting_handoff_message, (0, message))
        self.assertTrue(call.handoff_message_retried)

        call.active_response_id = call.audio_response_id = 'retried'
        call.handoff_response = ('retried', message)
        call.output_transcript = message
        call.outbuf.extend(call.silence)
        call.on_response_done({'id': 'retried', 'status': 'completed'})
        self.assertTrue(call.outbuf)
        self.assertFalse(call.hold_audio(call.active_response_id))

    async def test_fixed_handoff_question_queues_audio_once_for_current_draft(self):
        call = Call(SimpleNamespace(backend=None, core=None), 'fixture', None)
        call.send_ws = AsyncMock()
        call.connect_operator = call.use_handoff_clips = True
        call.context.version = 1

        await call.voice_ticket_summary(call.epoch)

        self.assertGreater(len(call.outbuf), 8000)
        self.assertEqual(call.pending_spoken, (0, HANDOFF_QUESTION))
        self.assertEqual(call.pending_prompt, (0, 1))
        self.assertIsNone(call.context.prompt_epoch)
        call.send_ws.assert_not_awaited()

    async def test_crm_tool_reads_linked_account_without_pin_and_stops_after_revocation(self):
        core = SimpleNamespace(
            lookup_caller=AsyncMock(return_value={'status': 'found', 'first_name': 'Анна'}),
            get_account=AsyncMock(return_value={'balance_kopecks': 45000, 'payments': []}),
            revoke_identification=AsyncMock(),
        )
        context = CallContext(None, '+70000000042', core)
        context.request = AsyncMock(return_value={'status': 'ready'})
        context.core_active = asyncio.get_running_loop().create_future()
        context.core_active.set_result('call-fixture')
        balance = {'name': 'get_balance', 'call_id': 'balance'}
        self.assertEqual(await context.run_tool(balance, 0, None, '', None), {'status': 'account_unavailable'})
        core.get_account.assert_not_awaited()

        await context.lookup()
        balance['call_id'] = 'linked-balance'
        result = await context.run_tool(balance, 0, None, '', None)
        self.assertEqual(result['data']['balance_rub'], 450)
        core.get_account.assert_awaited_once_with('call-fixture')
        self.assertNotIn('start_customer_verification', {tool['name'] for tool in TOOLS})

        await context.handle_tool('revoke_customer_verification', {}, 0, None, '', None)
        core.revoke_identification.assert_awaited_once_with('call-fixture')
        self.assertEqual(await context.run_tool(balance, 0, None, '', None), {'status': 'account_unavailable'})

    async def test_connected_operator_skips_ai_status_audio(self):
        call = Call(SimpleNamespace(backend=None, core=None), 'fixture', None)
        call.transferred = True
        call.send_ws = AsyncMock()
        await call.announce_transfer(0, {'status': 'waiting_for_operator'})
        call.send_ws.assert_not_awaited()

    async def test_transfer_tool_reports_queue_and_unavailable_as_distinct_results(self):
        for status, spoken in (
            ('waiting_for_operator', 'Обращение сохранено. Звонок в очереди к специалисту. Оставайтесь на линии.'),
            ('transfer_unavailable', 'Обращение сохранено. Сейчас соединить со специалистом не удалось.'),
        ):
            with self.subTest(status=status):
                call = Call(SimpleNamespace(backend=None, core=None), 'fixture', None)
                call.send_ws = AsyncMock()
                call.context.run_tool = AsyncMock(return_value={'status': status})

                await call.finish_tools([{'name': 'transfer_to_department', 'call_id': 'tool'}], 0, None, None)

                output, instruction, response = [sent.args[0] for sent in call.send_ws.await_args_list]
                self.assertEqual(json.loads(output['item']['output']), {'status': status})
                self.assertEqual(instruction['item']['role'], 'system')
                self.assertIn(spoken, instruction['item']['content'][0]['text'])
                self.assertEqual(response, {'type': 'response.create'})

    async def test_ari_starts_parallel_calls(self):
        ari = Ari(None, None)
        release = asyncio.Event()
        started = []

        async def supervise(call):
            started.append(call.caller_id)
            await release.wait()

        with patch.object(ari, 'supervise', supervise):
            for channel_id in ('first', 'second'):
                await ari.on_event({'type': 'StasisStart', 'channel': {'id': channel_id}})
            await asyncio.sleep(0)
            self.assertCountEqual(started, ['first', 'second'])
            self.assertIsNot(ari.calls['first'].context, ari.calls['second'].context)
            release.set()
            await asyncio.gather(*ari.jobs.values())

    async def test_transfer_requires_saved_ticket_and_connects_configured_operator(self):
        ari = Ari(None, None)
        ari.rest = AsyncMock()
        ari.safe_delete = AsyncMock()
        call = Call(ari, 'fixture', None)
        call.bridge_id = 'bridge'
        call.ws = SimpleNamespace(close=AsyncMock())
        saved = {'department': 'sales', 'ticket_id': 'IRIS-TEST'}
        self.assertEqual((await call.context.handle_tool('transfer_to_department', {}, 1, None, '', call.transfer))['status'], 'confirmation_required')
        call.context.request = AsyncMock(side_effect=lambda action, **args: {'status': args['new']})

        async def rest(method, path, **args):
            if path == '/channels':
                self.assertEqual(args['appArgs'], saved['ticket_id'])
                call.operator_ready.set()

        ari.rest.side_effect = rest
        with patch.dict('realtime_bridge.settings.department_endpoints', {'sales': 'PJSIP/sales'}):
            self.assertEqual((await call.transfer(saved))['status'], 'in_progress')
        self.assertTrue(call.transferred)
        self.assertEqual([args.args[1] for args in ari.rest.await_args_list],
                         ['/channels', '/bridges/bridge/addChannel', '/bridges/bridge/removeChannel'])
        call.ws.close.assert_awaited_once()

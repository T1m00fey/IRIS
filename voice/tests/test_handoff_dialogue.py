import asyncio
import base64
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import WSMsgType

from call_context import HANDOFF_QUESTION
from db_backend import consent_words, is_affirmative
from realtime_bridge import Call, MAX_TOOL_ROUNDS, asks_handoff_status, requests_operator


class HandoffDialogueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.call = Call(SimpleNamespace(backend=None, core=None), 'fixture', None)
        self.call.context.request = AsyncMock(return_value={'status': 'recorded'})
        self.call.send_ws = AsyncMock()
        self.call.conversation_ready.set()

    async def response_turn(self, customer, assistant, *, tool=None, late_transcription=False):
        transcription = {
            'type': 'conversation.item.input_audio_transcription.completed', 'item_id': 'speech', 'transcript': customer,
        }
        response = {'id': 'response', 'status': 'completed', 'output': [tool] if tool else []}
        call = self.call

        class Socket:
            close_code = 1000

            def exception(self):
                return None

            async def __aiter__(self):
                events = [
                    {'type': 'input_audio_buffer.speech_started', 'item_id': 'speech'},
                    {'type': 'response.created', 'response': {'id': 'response'}},
                    {'type': 'response.output_audio.delta', 'response_id': 'response', 'item_id': 'message',
                     'delta': base64.b64encode(b'\x00\x01' * 320).decode()},
                    {'type': 'response.output_audio_transcript.done', 'response_id': 'response', 'transcript': assistant},
                    {'type': 'response.done', 'response': response},
                ]
                events.insert(len(events) if late_transcription else 2, transcription)
                for event in events:
                    yield SimpleNamespace(type=WSMsgType.TEXT, data=json.dumps(event))
                    if (event is transcription and late_transcription) or event['type'] == 'response.output_audio.delta':
                        if call.active_response_id == 'response':
                            assert call.hold_audio('response')

        call.ws = Socket()
        await call.from_yandex()
        while call.tool_tasks:
            await asyncio.gather(*call.tool_tasks)

    async def test_live_request_discards_recap_even_when_transcript_arrives_late(self):
        self.call.last_issue = 'Пропал интернет на всех устройствах'
        self.call.context.request.side_effect = lambda action, **_: (
            {'status': 'draft', 'version': 1, 'department': 'technical_support', 'description': 'Пропал интернет.'}
            if action == 'prepare_ticket' else {'status': 'recorded'}
        )

        await self.response_turn('Можно меня переключить на живого оператора?',
                                 'Вы рассказали, что вчера пропал интернет и роутер перезагружали.',
                                 late_transcription=True)

        self.assertFalse(self.call.outbuf)
        self.assertIsNone(self.call.pending_spoken)
        self.assertTrue(self.call.connect_operator)
        prepare = next(call for call in self.call.context.request.await_args_list if call.args[0] == 'prepare_ticket')
        self.assertIn('на всех устройствах', prepare.kwargs['description'])
        prompt = self.call.send_ws.await_args_list[-2].args[0]['item']['content'][0]['text']
        self.assertIn(HANDOFF_QUESTION, prompt)
        self.assertNotIn('пропал интернет', prompt.lower())

    async def test_status_question_reports_unsaved_request_without_retrying_transfer(self):
        self.call.transfer = AsyncMock()
        self.call.context.run_tool = AsyncMock()
        tool = {'type': 'function_call', 'name': 'transfer_to_department', 'call_id': 'transfer'}

        await self.response_turn('По какому именно отделу ты меня перевела?', 'Уже перевела.', tool=tool)

        self.assertFalse(self.call.outbuf)
        self.call.transfer.assert_not_awaited()
        self.call.context.run_tool.assert_not_awaited()
        prompt = self.call.send_ws.await_args_list[-2].args[0]['item']['content'][0]['text']
        self.assertIn('Заявка пока не сохранена', prompt)

    async def test_agreement_after_offer_opens_draft_and_waits_for_formal_consent(self):
        self.call.last_issue = 'Мой платеж не зачислился'
        self.call.recent_dialog.append(('assistant', 'Могу подготовить обращение, чтобы специалист связался с вами.'))
        self.call.context.request.side_effect = lambda action, **_: (
            {'status': 'draft', 'version': 1, 'department': 'technical_support', 'description': 'Платёж не зачислился.'}
            if action == 'prepare_ticket' else {'status': 'recorded'}
        )
        self.call.confirm_ticket = AsyncMock(return_value={'status': 'confirmation_required'})
        tool = {'type': 'function_call', 'name': 'confirm_ticket', 'call_id': 'confirm'}

        await self.response_turn('Да, давай', 'Я уже отправила заявку оператору.', tool=tool)

        self.assertIsNone(self.call.context.saved)
        self.assertEqual(self.call.context.version, 1)
        self.assertIn('Передать обращение специалисту?',
                      self.call.send_ws.await_args_list[-2].args[0]['item']['content'][0]['text'])
        self.assertFalse(self.call.outbuf)

    async def test_confirmed_ticket_is_saved_even_when_the_model_requests_an_unrelated_read(self):
        self.call.context.version = 1
        self.call.context.prompt_epoch = self.call.epoch
        self.call.confirm_ticket = AsyncMock(return_value={'status': 'saved'})
        self.call.context.run_tool = AsyncMock(return_value={'status': 'account_unavailable'})
        self.call.announce_transfer = AsyncMock()
        tool = {'type': 'function_call', 'name': 'get_customer_details', 'call_id': 'details'}

        await self.response_turn('Да, передавайте.', 'Сначала проверю данные договора.', tool=tool)

        self.call.confirm_ticket.assert_awaited_once_with(
            {'name': 'confirm_ticket', 'call_id': 'consent:speech'}, 1, 'speech', 'Да, передавайте.',
        )
        self.call.announce_transfer.assert_awaited_once_with(1, {'status': 'saved'})
        self.call.context.run_tool.assert_not_awaited()
        self.assertFalse(self.call.outbuf)

    async def test_declining_handoff_and_asking_for_balance_does_not_reopen_consent(self):
        self.call.context.version = 1
        self.call.context.prompt_epoch = self.call.epoch
        self.call.connect_operator = True
        self.call.context.run_tool = AsyncMock(return_value={'status': 'found', 'data': {'balance_rub': 50}})
        tool = {'type': 'function_call', 'name': 'get_balance', 'call_id': 'balance'}

        await self.response_turn('Нет, скажите лучше, какой у меня баланс.', '', tool=tool, late_transcription=True)
        await self.call.finish_tools([{'name': 'prepare_ticket', 'call_id': 'redraft'}], 1, 'speech', self.call.transcript)

        self.assertTrue(self.call.turn_consent_declined)
        self.assertFalse(self.call.connect_operator)
        self.call.context.run_tool.assert_awaited_once()
        self.assertEqual(self.call.context.run_tool.await_args.args[0], tool)
        output = self.call.send_ws.await_args_list[-2].args[0]['item']['output']
        self.assertEqual(json.loads(output), {'status': 'confirmation_declined'})

    async def test_tool_limit_gives_the_caller_a_voice_response_without_more_tools(self):
        self.call.tool_rounds = MAX_TOOL_ROUNDS
        self.call.context.run_tool = AsyncMock(return_value={'status': 'account_unavailable'})
        tool = {'name': 'get_balance', 'call_id': 'balance'}

        await self.call.finish_tools([tool], self.call.epoch, 'speech', None)

        self.call.context.run_tool.assert_awaited_once()
        self.call.send_ws.assert_awaited_with({'type': 'response.create', 'response': {'tool_choice': 'none'}})
        self.call.tool_rounds += 1
        await self.call.finish_tools([{**tool, 'call_id': 'unexpected'}], self.call.epoch, 'speech', None)
        self.call.context.run_tool.assert_awaited_once()
        self.assertEqual(json.loads(self.call.send_ws.await_args.args[0]['item']['output']),
                         {'status': 'tool_limit_reached'})

    def test_current_transfer_question_is_distinguished_from_past_tickets(self):
        for text in ('Вы меня уже соединили?', 'Соединили меня?', 'Какому оператору передали обращение?'):
            with self.subTest(text=text):
                self.assertTrue(asks_handoff_status(consent_words(text)))
        for text in ('Вчера оператор сохранил заявку?', 'В прошлый раз вы передали заявку?',
                     'В прошлый звонок меня уже соединили?', 'Меня подключили к интернету?'):
            with self.subTest(text=text):
                self.assertFalse(asks_handoff_status(consent_words(text)))

    def test_colloquial_operator_requests_and_consent(self):
        for text in ('Соедините, пожалуйста, со специалистом', 'Можно в отдел продаж', 'Оператора, пожалуйста',
                     'Хочу поговорить с человеком', 'Переведи меня на оператора'):
            with self.subTest(text=text):
                self.assertTrue(requests_operator(consent_words(text)))
        for text in ('Не соединяйте с оператором', 'По какому отделу ты меня перевела?'):
            with self.subTest(text=text):
                self.assertFalse(requests_operator(consent_words(text)))
        self.assertTrue(is_affirmative('Да, давай.'))
        self.assertFalse(is_affirmative('Да, давай потом.'))

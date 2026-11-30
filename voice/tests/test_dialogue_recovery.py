import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import WSMsgType

from realtime_bridge import Call


class DialogueRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.call = Call(SimpleNamespace(backend=None, core=None), 'fixture', None)
        self.call.send_ws = AsyncMock()
        self.call.context.request = AsyncMock(return_value={'status': 'ok'})
        self.call.conversation_ready.set()

    async def process_events(self, *events):
        class Socket:
            close_code = 1000

            def exception(self):
                return None

            async def __aiter__(self):
                for event in events:
                    yield SimpleNamespace(type=WSMsgType.TEXT, data=json.dumps(event))

        self.call.ws = Socket()
        try:
            await self.call.from_yandex()
        finally:
            if self.call.tool_tasks:
                await asyncio.gather(*self.call.tool_tasks)

    async def test_recovery_restores_last_question_and_discards_its_one_time_instruction(self):
        self.call.recent_dialog.extend([
            ('customer', 'Нужен интернет в квартиру.'),
            ('assistant', 'Сколько человек будет пользоваться интернетом?'),
        ])

        await self.call.restore_yandex_dialog(repeat_last=False, repeat_consent=False)
        history, instruction, response = [entry.args[0] for entry in self.call.send_ws.await_args_list]
        self.assertIn('Сколько человек', history['item']['content'][0]['text'])
        self.assertIn('повтори последний вопрос', instruction['item']['content'][0]['text'])
        self.assertEqual(response, {'type': 'response.create'})

        await self.process_events(
            {'type': 'response.created', 'response': {'id': 'recovery'}},
            {'type': 'response.done', 'response': {'id': 'recovery', 'status': 'completed'}},
        )

        self.assertEqual(self.call.send_ws.await_args.args[0], {
            'type': 'conversation.item.delete', 'item_id': instruction['item']['id'],
        })

    async def test_recovery_keeps_short_numbers_in_context_without_persisting_them(self):
        self.call.record_transcript('customer', '3', 'users')
        self.call.record_transcript('customer', '123456', 'pin')

        await self.call.restore_yandex_dialog(repeat_last=False, repeat_consent=False)

        history, instruction, _ = [entry.args[0] for entry in self.call.send_ws.await_args_list]
        self.assertIn('["customer", "3"]', history['item']['content'][0]['text'])
        self.assertNotIn('123456', history['item']['content'][0]['text'])
        self.assertIn('Ответь на последнюю реплику', instruction['item']['content'][0]['text'])
        self.call.context.request.assert_not_awaited()

    async def test_recovery_repeats_the_current_consent_after_unrecognized_reply(self):
        await self.call.on_speech({'item_id': 'reply'})
        self.call.context.version = 1
        self.call.context.prompt_epoch = self.call.epoch - 1
        self.call.context.summary_text = 'Интернет пропал.'
        self.call.transcript.set_result('')

        repeat_consent = self.call.interrupted_consent(repeat_last=True)
        self.assertTrue(repeat_consent)
        await self.call.reset_yandex_session()
        await self.call.restore_yandex_dialog(repeat_last=True, repeat_consent=repeat_consent)

        instruction, response = [entry.args[0] for entry in self.call.send_ws.await_args_list]
        self.assertIn('Интернет пропал. Передать обращение специалисту?', instruction['item']['content'][0]['text'])
        self.assertEqual(response, {'type': 'response.create'})
        self.assertIsNone(self.call.context.prompt_epoch)

    async def test_recovery_never_reuses_an_old_consent_request(self):
        self.call.context.version = 1
        self.call.context.prompt_epoch = self.call.epoch
        self.call.connect_operator = True
        await self.process_events(
            {'type': 'input_audio_buffer.speech_started', 'item_id': 'decline'},
            {'type': 'input_audio_buffer.committed', 'item_id': 'decline'},
            {'type': 'conversation.item.input_audio_transcription.completed',
             'item_id': 'decline', 'transcript': 'Не соединяйте меня с оператором'},
        )
        self.assertFalse(self.call.interrupted_consent(repeat_last=False))
        await self.process_events(
            {'type': 'input_audio_buffer.speech_started', 'item_id': 'unrelated'},
            {'type': 'input_audio_buffer.committed', 'item_id': 'unrelated'},
            {'type': 'conversation.item.input_audio_transcription.completed',
             'item_id': 'unrelated', 'transcript': 'Да'},
        )

        self.assertFalse(self.call.interrupted_consent(repeat_last=False))

    async def test_late_commit_transcript_and_response_cannot_replace_current_turn(self):
        await self.process_events(
            {'type': 'input_audio_buffer.speech_started', 'item_id': 'previous'},
            {'type': 'response.created', 'response': {'id': 'previous-response'}},
            {'type': 'input_audio_buffer.speech_started', 'item_id': 'current'},
            {'type': 'input_audio_buffer.committed', 'item_id': 'previous'},
            {'type': 'response.created', 'response': {'id': 'previous-response'}},
            {'type': 'response.created', 'response': {'id': 'current-response'}},
            {'type': 'conversation.item.input_audio_transcription.completed',
             'item_id': 'previous', 'transcript': 'Соедините с оператором'},
            {'type': 'conversation.item.input_audio_transcription.completed',
             'item_id': 'current', 'transcript': 'Три человека'},
            {'type': 'response.done', 'response': {'id': 'previous-response', 'status': 'completed'}},
            {'type': 'input_audio_buffer.committed', 'item_id': 'current'},
        )

        self.assertEqual(self.call.user_item_id, 'current')
        self.assertEqual(self.call.transcript.result(), 'Три человека')
        self.assertFalse(self.call.connect_operator)
        self.assertEqual(self.call.active_response_id, 'current-response')
        self.call.send_ws.assert_awaited_once_with({'type': 'response.cancel', 'response_id': 'previous-response'})

    async def test_plain_decline_blocks_a_model_tool_from_reopening_consent(self):
        self.call.context.version = 1
        self.call.context.prompt_epoch = self.call.epoch
        self.call.connect_operator = True
        self.call.context.run_tool = AsyncMock()
        await self.process_events(
            {'type': 'input_audio_buffer.speech_started', 'item_id': 'decline'},
            {'type': 'input_audio_buffer.committed', 'item_id': 'decline'},
            {'type': 'response.created', 'response': {'id': 'response'}},
            {'type': 'response.done', 'response': {'id': 'response', 'status': 'completed', 'output': [{
                'type': 'function_call', 'name': 'transfer_to_department', 'call_id': 'tool',
            }]}},
            {'type': 'conversation.item.input_audio_transcription.completed', 'item_id': 'decline', 'transcript': 'Нет'},
        )

        self.call.context.run_tool.assert_not_awaited()
        output, response = [entry.args[0] for entry in self.call.send_ws.await_args_list]
        self.assertEqual(json.loads(output['item']['output']), {'status': 'confirmation_declined'})
        self.assertEqual(response, {'type': 'response.create'})
        self.assertFalse(self.call.interrupted_consent(repeat_last=False))

    async def test_interruption_removes_an_unheard_assistant_item(self):
        self.call.active_response_id = 'answer'
        self.call.tracked_item = ('unheard', 0)

        await self.call.on_speech({'item_id': 'interruption'})

        self.assertEqual(self.call.send_ws.await_args.args[0], {
            'type': 'conversation.item.delete', 'item_id': 'unheard',
        })

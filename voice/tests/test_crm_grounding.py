import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from call_context import CallContext


class CRMToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.core = SimpleNamespace(
            lookup_caller=AsyncMock(), get_account=AsyncMock(), revoke_identification=AsyncMock(),
        )
        self.context = CallContext(None, '+70000000042', self.core)
        self.context.request = AsyncMock(return_value={'status': 'ready'})
        self.context.caller_found = True
        self.context.core_active = asyncio.get_running_loop().create_future()
        self.context.core_active.set_result('call-fixture')

    async def test_partial_lookup_does_not_interrupt_the_call(self):
        self.core.lookup_caller.return_value = {'first_name': 'Анна'}

        self.assertEqual(await self.context.lookup(), 'unavailable')
        self.assertFalse(self.context.caller_found)
        self.assertIsNone(self.context.greeting_name)

    async def test_malformed_data_is_never_returned_or_registered_as_checked(self):
        for action, data in (
            ('details', {'number': 'fixture'}),
            ('balance', {'balance_kopecks': True, 'payments': []}),
            ('payments', {'payments': [{'amount_kopecks': 4000, 'status': 'credited'}]}),
            ('incidents', {'active_incidents': 'Линия исправна'}),
            ('incidents', {'active_incidents': [{'title': 'Авария'}]}),
        ):
            with self.subTest(action=action, data=data):
                self.core.get_account.return_value = data
                self.assertEqual(await self.context.read_crm(action), {'status': 'account_unavailable'})
        self.context.request.assert_not_awaited()

    async def test_empty_crm_history_means_no_registered_entries(self):
        self.core.get_account.return_value = {'active_incidents': [], 'payments': []}

        for action in ('incidents', 'payments'):
            with self.subTest(action=action):
                self.assertEqual(await self.context.read_crm(action), {'status': 'found', 'data': []})
                self.context.request.assert_awaited_with('crm_checked', action_name=action, has_entries=False)

    async def test_address_is_reused_for_the_ticket_and_a_correction_blocks_checks_at_the_old_address(self):
        service_address = 'Санкт-Петербург, ул. Модельная, д. 12'
        new_address = 'Санкт-Петербург, ул. Модельная, д. 18'
        self.core.lookup_caller.return_value = {'status': 'found', 'service_address': service_address}
        self.core.get_account.return_value = {'active_incidents': []}
        lookup = await self.context.lookup()
        self.assertIn(service_address, self.context.context_message(lookup))
        self.assertNotIn(service_address, self.context.greeting_question(lookup))

        async def tool(name, **args):
            return await self.context.handle_tool(name, args, 1, 'turn', '', None)

        for _ in range(2):
            self.assertEqual(await tool('get_active_incidents'), {'status': 'found', 'data': []})
        self.core.get_account.assert_awaited_once_with('call-fixture')

        await tool('prepare_ticket', department='technical_support')
        self.assertEqual(self.context.request.await_args.kwargs['card']['address'], service_address)
        await tool('prepare_ticket', department='sales')
        self.assertNotIn('address', self.context.request.await_args.kwargs['card'])

        self.context.version, self.context.prompt_epoch = 1, 1
        await tool('set_request_address', address=new_address)
        self.assertIsNone(self.context.version)
        self.assertIsNone(self.context.prompt_epoch)
        self.context.request.assert_awaited_with('clear_address_checks')
        self.assertIn(new_address, self.context.context_message(lookup))
        self.assertEqual(await tool('get_active_incidents'), {'status': 'address_unavailable'})
        self.core.get_account.assert_awaited_once_with('call-fixture')
        await tool('check_connection_availability')
        self.context.request.assert_awaited_with('check_connection_availability', address=new_address)
        await tool('prepare_ticket', department='technical_support')
        self.assertEqual(self.context.request.await_args.kwargs['card']['address'], new_address)

        await tool('revoke_customer_verification')
        self.assertNotIn(service_address, self.context.context_message(lookup))
        self.assertIn(new_address, self.context.context_message(lookup))

    async def test_legacy_backend_also_distinguishes_empty_history_from_outage(self):
        self.context.core = None
        self.context.request.side_effect = [
            {'status': 'unavailable', 'data': []},
            {'status': 'backend_unavailable'},
        ]

        self.assertEqual(await self.context.read_crm('incidents'), {'status': 'found', 'data': []})
        self.assertEqual(await self.context.read_crm('incidents'), {'status': 'backend_unavailable'})

    async def test_zero_balance_and_unknown_last_payment_are_kept_distinct(self):
        for history in (None, {'status': 'credited'}, [{'status': 'pending'}], [{'status': 'credited'}]):
            with self.subTest(history=history):
                self.core.get_account.return_value = {'balance_kopecks': 0, 'payments': history}

                result = await self.context.read_crm('balance')

                self.assertEqual(result, {'status': 'found', 'data': {
                    'balance_rub': 0, 'debt_rub': 0, 'last_payment_at': None,
                }})

    async def test_crm_returns_payment_status_and_reported_date(self):
        paid_at = '2026-11-29T12:00:00Z'
        credited_at = '2026-11-29T12:03:00Z'
        self.core.get_account.return_value = {'balance_kopecks': -45050, 'payments': [
            {'status': 'pending', 'paid_at': '2026-11-30T12:00:00Z', 'credited_at': None, 'amount_kopecks': 45050},
            {'status': 'credited', 'paid_at': paid_at, 'credited_at': credited_at, 'amount_kopecks': 90099},
        ]}

        self.assertEqual(await self.context.read_crm('balance'), {'status': 'found', 'data': {
            'balance_rub': -450.50, 'debt_rub': 450.50, 'last_payment_at': paid_at,
        }})
        payments = (await self.context.read_crm('payments'))['data']
        self.assertEqual(payments[0]['status'], 'pending')
        self.assertIsNone(payments[0]['credited_at'])
        self.assertEqual(payments[1], {
            'amount_rub': 900.99, 'status': 'credited', 'occurred_at': paid_at, 'credited_at': credited_at,
        })

    async def test_revocation_supersedes_an_in_flight_crm_check(self):
        self.core.get_account.return_value = {'balance_kopecks': 12300, 'payments': []}
        check_started = asyncio.Event()
        release_check = asyncio.Event()

        async def request(action, **kwargs):
            if action == 'crm_checked':
                check_started.set()
                await release_check.wait()
            return {'status': 'recorded'}

        self.context.request.side_effect = request
        reading = asyncio.create_task(self.context.read_crm('balance'))
        try:
            await asyncio.wait_for(check_started.wait(), timeout=1)
            await self.context.handle_tool('revoke_customer_verification', {}, 0, None, '', None)
        finally:
            release_check.set()

        self.assertEqual(await reading, {'status': 'account_unavailable'})

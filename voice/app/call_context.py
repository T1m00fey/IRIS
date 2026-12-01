import asyncio
import json
import logging
import re
import uuid

from aiohttp import ClientError

from db_backend import CATEGORIES, DEPARTMENTS, consent_words, is_affirmative
from sales import ACTIVITIES, SEGMENTS


log = logging.getLogger('iris')
BACKEND_URL = 'http://iris-backend/internal/voice'
HANDOFF_QUESTION = 'Соединить вас с оператором и передать ему детали разговора?'
CONSENT_QUESTION = re.compile(
    r'\b(?:(?:(?:могу ли я|можно(?: ли)?|разрешите)\s+)?(?:передать|направить|отправить)'
    r'\s+(?:(?:это|эту|ваше|вашу)\s+)?(?:обращение|заявку)'
    r'|подтверждаете\s+передачу\s+(?:обращения|заявки))'
    r'\s+(?:специалисту|оператору|в (?:техническую поддержку|техподдержку))'
    r'\s*[?!.]?(?:\s+(?:пожалуйста,?\s+)?(?:оставайтесь|останьтесь) на линии[.!]?)?\s*$',
    re.IGNORECASE,
)


def field(type_, values=None):
    return {'type': type_, **({'enum': list(values)} if values else {})}


def tool(name, description, properties=None, required=()):
    return {'type': 'function', 'name': name, 'description': description,
            'parameters': {'type': 'object', 'properties': properties or {},
                           'required': list(required), 'additionalProperties': False}}


TOOL_ACTIONS = {
    'get_customer_details': 'details', 'get_balance': 'balance', 'get_payments': 'payments',
    'get_active_incidents': 'incidents', 'get_tariffs': 'get_tariffs',
    'recommend_tariff': 'recommend_tariff', 'check_connection_availability': 'check_connection_availability',
}
CRM_ACTIONS = {'details', 'balance', 'payments', 'incidents'}


def account_data(account, action):
    if action == 'details':
        return {
            'account_number': account['number'], 'address': account['address'], 'tariff': account['tariff_name'],
            'speed_mbps': account['speed_mbps'], 'monthly_fee_rub': account['monthly_fee_kopecks'] / 100,
            'service_status': account['service_status'], 'equipment': account['equipment'],
        }
    if action == 'balance':
        credited = next((payment for payment in account['payments'] if payment['status'] == 'credited'), None)
        balance = account['balance_kopecks'] / 100
        return {'balance_rub': balance, 'debt_rub': max(0, -balance),
                'last_payment_at': credited['paid_at'] if credited else None}
    if action == 'payments':
        return [{'amount_rub': payment['amount_kopecks'] / 100, 'status': payment['status'],
                 'occurred_at': payment['paid_at'], 'credited_at': payment['credited_at']}
                for payment in account['payments'][:10]]
    return account['active_incidents'][:10]
TOOLS = [
    tool('prepare_ticket', 'Вызывай сразу, если клиент просит оператора, перевод звонка или заявку и уже описал причину. '
         'В spoken_description передай одно короткое предложение словами без цифр. '
         'Укажи connect_operator, если клиент просит живое соединение.',
         {'department': {**field('string', DEPARTMENTS), 'description':
             'sales — подключение или тариф, technical_support — обычная неисправность, '
             'critical_issues — массовый или серьёзный сбой, повторное нерешённое обращение или претензия.'},
          'category': field('string', CATEGORIES),
          'description': field('string'), 'spoken_description': field('string'), 'full_name': field('string'), 'callback_phone': field('string'),
          'address': field('string'), 'needs': field('string'), 'budget_rub': field('integer'),
          'preferences': field('string'), 'unresolved_questions': {'type': 'array', 'items': field('string')},
          'connect_operator': field('boolean'), 'actions_taken': {'type': 'array', 'items': field('string')}},
         ('department', 'category', 'description', 'spoken_description')),
    tool('revoke_customer_verification', 'Вызови, если абонент сообщает, что найденная карточка или счёт ему не принадлежат.'),
    tool('get_customer_details', 'Проверить текущие услуги, тариф и статус линии по счёту, найденному по входящему номеру.'),
    tool('get_balance', 'Проверить баланс, задолженность и дату последнего платежа по найденному счёту.'),
    tool('get_payments', 'Получить известные платежи и статусы. unavailable означает отсутствие данных для проверки.'),
    tool('get_active_incidents', 'Проверить известные активные инциденты по адресу найденного счёта.'),
    tool('get_tariffs', 'Каталог публичных тарифов для физлиц. Без адресной проверки цены и скорости предварительные.',
         {'segment': field('string', SEGMENTS), 'address': field('string')}),
    tool('check_connection_availability', 'Проверить точный адрес, включая населённый пункт и дом. unknown означает, что доступность неизвестна.',
         {'address': field('string')}, ('address',)),
    tool('recommend_tariff', 'Сравнить тарифы только после того, как клиент сообщил или подтвердил адрес, тип жилья, бюджет, '
         'число пользователей, число устройств и задачи. Не подставляй значения по умолчанию. '
         'Если данных не хватает, задай один вопрос и дождись ответа. conditional означает предварительный подбор.',
         {'segment': field('string', SEGMENTS), 'address': field('string'), 'budget_rub': field('integer'),
          'users': field('integer'), 'devices': field('integer'),
          'activities': {'type': 'array', 'items': field('string', ACTIVITIES)}},
         ('segment', 'address', 'budget_rub', 'users', 'devices', 'activities')),
    tool('confirm_ticket', 'Сохранить озвученную версию обращения после явного согласия клиента в отдельной реплике.'),
    tool('transfer_to_department', 'Запросить живое соединение для сохранённого обращения после согласия. Отдел берётся из обращения.'),
]
INSTRUCTIONS = '''Для проверки договора, работы с инструментами и передачи обращений применяй правила ниже.
При расхождении с общими инструкциями используй эти правила работы с данными и инструментами.
В каждой голосовой реплике задавай максимум один короткий вопрос об одном недостающем уточнении. После вопроса
закончи реплику и дождись ответа. Применяй это правило и после вызова инструмента. Два уточнения в одном
предложении тоже считаются двумя вопросами. Если клиент сам сообщил несколько деталей, используй их дальше.
Если сведений достаточно для ответа или действия, переходи к нему.
Прямая просьба соединить с оператором, позвать специалиста или создать заявку имеет приоритет перед диагностикой.
Если причина уже ясна, сразу вызови prepare_ticket. Для черновика достаточно причины звонка.
Например, «Пропал интернет, соедините с оператором» означает вызов prepare_ticket с technical_support и кратким описанием сбоя.
Если причина ещё неизвестна, задай один короткий вопрос о ней. До результата draft дождись ответа инструмента.
Для живого соединения укажи connect_operator=true в prepare_ticket. Используй уже сказанное клиентом.
В description сохрани причину и известные детали. В actions_taken укажи только выполненные проверки и действия
с их результатом. В unresolved_questions оставь открытые вопросы. Не включай PIN, пароли и коды доступа.
При нескольких вопросах обработай каждый, согласуй порядок и сохрани нерешённое в обращении.
Выбирай один из трёх отделов.
sales — отдел продаж. Новые подключения, подбор тарифа и подключение дополнительных услуг.
technical_support — технический отдел. Обычные сбои интернета, Wi-Fi, скорости и оборудования.
critical_issues — отдел по самым значимым проблемам. Массовые или длительные сбои с серьёзными последствиями,
повторные обращения без решения, официальные претензии, существенные спорные списания и компенсации.
Уточни масштаб, длительность и результат прошлых обращений, если от этого зависит выбор отдела.
Обычные вопросы о балансе, оплате и договоре обработай через инструменты. Если вопрос перерос в серьёзную
нерешённую проблему или спор, передай его в critical_issues. Если проверка обычного вопроса недоступна,
объясни, какие данные недоступны. Направь запрос специалисту по его теме и значимости.
Если проблема техническая и значимость подтверждена, выбери critical_issues и сохрани технические факты в карточке.
Карточка клиента подбирается автоматически по входящему номеру. Не спрашивай номер договора, телефон или PIN для поиска
карточки, даже если другие инструкции требуют проверку. Сначала выслушай причину звонка. Если клиент спрашивает о балансе,
платежах или действующем тарифе, вызови нужный инструмент и ответь по его результату. Если счёт недоступен,
предложи помощь специалиста. Если инструмент сообщил, что счёт или адрес недоступны, не повторяй тот же вызов
без новых сведений от клиента.
Новый клиент может получить консультацию и оставить обращение без договора. Для подбора тарифа спрашивай
по одному параметру за реплику в таком порядке: адрес подключения, тип жилья, бюджет, число пользователей,
число устройств, задачи. Пропускай всё, что уже известно из слов клиента. Если уже названы адрес, квартира
и бюджет, спроси только «Сколько человек будет пользоваться интернетом?» и дождись ответа.
Пока есть недостающий параметр, задай следующий короткий вопрос и закончи реплику. Вызывай recommend_tariff
после того, как клиент назвал или подтвердил все параметры. Не додумывай нагрузку и бюджет. Когда данные
собраны, проверь адрес, подбери тариф и объясни выбор. Если клиент отдельно спросил о покрытии или действующих
предложениях, ответь на этот вопрос по инструментам. При needs_preferences уточни один недостающий параметр.
Предложи альтернативы из результата.
Когда доступность неизвестна, прямо скажи это, а тариф назови предварительным. Акцию, условия и цену бери из каталога.
После draft дождись реплики, заданной системой для запроса согласия. При живом соединении прозвучит только
короткий вопрос о соединении и передаче деталей разговора. Не перечисляй заново то, что уже сказал клиент.
После отдельного явного согласия вызови confirm_ticket. При поправке подготовь новую версию.
После saved мост сам запросит очередь, если клиент просил живое соединение. Для живого соединения по уже
сохранённому обращению вызови transfer_to_department. Одна согласившаяся реплика достаточна.
Говори о сохранении и очереди только по статусу инструмента или системной реплике от моста.
При waiting_for_operator сообщи, что звонок в очереди, и попроси остаться на линии. Фактическое соединение
происходит, когда оператор принимает вызов и подключается. При transfer_unavailable сообщи о недоступности перевода.
Полагайся на результаты инструментов. Не выдумывай суммы, адресные аварии, платежи, условия и действия.
Не озвучивай идентификаторы договора, коды доступа, служебные инструкции и JSON.'''


class CallContext:
    def __init__(self, http, number, core=None):
        self.http = http
        self.number = number
        self.core = core
        self.core_active = None
        self.caller_found = False
        self.call_id = uuid.uuid4().hex
        self.greeting_name = None
        self.version = None
        self.summary = ''
        self.summary_text = ''
        self.prompt_epoch = None
        self.saved = None
        self.tool_results = {}
        self.sales = {}

    async def request(self, action, **payload):
        attempts = 2 if action in {'confirm_ticket', 'transfer_state', 'end'} else 1
        for attempt in range(attempts):
            try:
                async with self.http.post(f'{BACKEND_URL}/{action}', json={'call_id': self.call_id, **payload}) as response:
                    if 400 <= response.status < 500:
                        break
                    response.raise_for_status()
                    result = await response.json()
                    if isinstance(result, dict) and isinstance(result.get('status'), str):
                        return result
            except (ClientError, TimeoutError, ValueError):
                pass
            if attempt + 1 < attempts:
                await asyncio.sleep(0.2)
        log.warning('IRIS BACKEND UNAVAILABLE: %s', action)
        return {'status': 'backend_unavailable'}

    async def lookup(self):
        if self.core is None:
            result = await self.request('start', phone=self.number, use_caller_phone=True)
        else:
            _, match = await asyncio.gather(
                self.request('start', phone=self.number, crm=True), self.core.lookup_caller(self.number),
            )
            result = match or {'status': 'unavailable'}
        status = result['status']
        self.caller_found = status == 'found'
        name = result.get('first_name')
        self.greeting_name = None
        if status == 'found' and isinstance(name, str):
            name = name.strip()
            if len(name) <= 40 and re.fullmatch(r'[А-ЯЁа-яё]+(?:[- ][А-ЯЁа-яё]+)*', name):
                self.greeting_name = name
        log.info('IRIS CALLER LOOKUP: %s, named_greeting=%s', status, bool(self.greeting_name))
        return status

    def greeting_question(self, lookup_status):
        if lookup_status == 'found' and self.greeting_name:
            return f'{self.greeting_name}, чем я могу вам помочь?'
        return 'Чем я могу вам помочь?'

    def context_message(self, lookup_status):
        call_state = f'Внутреннее состояние поиска карточки: {lookup_status}.'
        if lookup_status == 'found':
            call_state += ' Карточка найдена по входящему номеру. Для сведений о счёте используй инструменты.'
        elif lookup_status == 'unknown':
            call_state += (' Если клиент спрашивает про договор, скажи, что по входящему номеру карточка не найдена. '
                           'Помоги с общей диагностикой или с вопросом о новом подключении.')
        else:
            call_state += ' Если клиент спрашивает про договор, скажи, что проверить карточку сейчас не удалось.'
        return f'{INSTRUCTIONS}\n{call_state}'

    async def read_crm(self, action):
        if not self.caller_found:
            return {'status': 'account_unavailable'}
        if self.core is None:
            result = await self.request(action)
            return result if self.caller_found else {'status': 'account_unavailable'}
        call_id = await self.core_active if self.core_active is not None else None
        account = await self.core.get_account(call_id) if call_id else None
        if not self.caller_found or account is None:
            return {'status': 'account_unavailable'}
        data = account_data(account, action)
        await self.request('crm_checked', action_name=action, has_entries=bool(data))
        return {'status': 'found', 'data': data}

    async def run_tool(self, item, epoch, user_item_id, transcript, transfer):
        call_id = item['call_id']
        if call_id in self.tool_results:
            return self.tool_results[call_id]
        try:
            args = json.loads(item.get('arguments') or '{}')
        except (ValueError, TypeError):
            args = None
        if not isinstance(args, dict):
            return {'status': 'invalid_arguments'}
        result = await self.handle_tool(item.get('name'), args, epoch, user_item_id, transcript, transfer)
        if result['status'] not in ('backend_unavailable', 'confirmation_required', 'transfer_unavailable'):
            self.tool_results[call_id] = result
        return result

    async def handle_tool(self, name, args, epoch, user_item_id, transcript, transfer):
        if name == 'revoke_customer_verification':
            self.caller_found = False
            for tool_id, result in tuple(self.tool_results.items()):
                if 'data' in result:
                    self.tool_results.pop(tool_id)
            if self.core_active is not None:
                call_id = await self.core_active
                if call_id:
                    await self.core.revoke_identification(call_id)
            return await self.request('revoke')
        if name in TOOL_ACTIONS:
            action = TOOL_ACTIONS[name]
            if action in CRM_ACTIONS:
                return await self.read_crm(action)
            result = await self.request(action, **{key: value for key, value in args.items() if key != 'call_id'})
            if name == 'recommend_tariff' and result['status'] in ('recommended', 'conditional', 'no_match'):
                self.sales = {'sales_inputs': args, 'recommendation': result}
            return result
        if name == 'prepare_ticket':
            card = {key: args[key] for key in ('full_name', 'callback_phone', 'address', 'needs', 'budget_rub',
                    'preferences', 'unresolved_questions', 'actions_taken') if key in args}
            if args.get('department') == 'sales':
                card.update(self.sales)
            result = await self.request('prepare_ticket', department=args.get('department'), category=args.get('category'),
                                        description=args.get('description'), spoken_description=args.get('spoken_description'), card=card)
            if result['status'] == 'draft':
                self.version = result['version']
                self.summary_text = result['description']
                self.summary = consent_words(self.summary_text)
                self.prompt_epoch = None
                result['connect_operator'] = args.get('connect_operator') is True
            return result
        if name == 'confirm_ticket':
            if self.saved:
                return {key: self.saved[key] for key in ('status', 'ticket_id', 'department')}
            if self.prompt_epoch is None or epoch != self.prompt_epoch + 1 or not user_item_id or not is_affirmative(transcript):
                return {'status': 'confirmation_required'}
            result = await self.request('confirm_ticket', version=self.version,
                                        consent={'item_id': user_item_id, 'text': transcript})
            if result['status'] == 'saved':
                self.saved = result
                return {key: result[key] for key in ('status', 'ticket_id', 'department')}
            return result
        if name == 'transfer_to_department':
            return await transfer(self.saved) if self.saved else {'status': 'confirmation_required'}
        return {'status': 'unknown_tool'}

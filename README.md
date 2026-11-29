<p align="center"><img src="frontend/public/iris.svg" width="68" height="68" alt="Логотип IRIS"></p>

<h1 align="center">I.R.I.S. · Голосовая приёмная SkyNet</h1>

<p align="center"><strong>Intelligent Routing &amp; Interaction System</strong><br>Интеллектуальная система маршрутизации и взаимодействия</p>

<p align="center">Команда <strong>Ergo</strong> · Хакатон <strong>SkyNet Signal</strong> · Задача № 1</p>

## Позвоните в IRIS

<p align="center"><img src="docs/assets/iris-call-qr.png" width="288" height="288" alt="QR-код для звонка на +7 812 509-52-84"></p>

<p align="center"><strong>+7 812 509-52-84</strong><br>Отсканируйте QR-код камерой телефона или наберите номер вручную.</p>

> «Я оплатил интернет, а он всё равно не работает».

Скажите эту фразу после приветствия. IRIS уточнит, что произошло. Затем попросите соединить вас с оператором и подтвердите передачу деталей разговора. На стенде с подключённым оператором он сможет принять тот же звонок в браузере. [Кабинет IRIS](https://www.iris.khokhden.ru/workspace)

## Как проходит звонок

| Этап | Что происходит |
| --- | --- |
| **Входящий звонок** | Абонент объясняет проблему обычной речью. При однозначном совпадении номера с карточкой CRM IRIS приветствует его по имени. |
| **Проверка по CRM** | По привязанному счёту IRIS может проверить баланс, известные платежи, тариф и зарегистрированные инциденты по адресу. Гость может описать проблему или спросить про подключение. |
| **Передача специалисту** | С согласия абонента IRIS сохраняет обращение и направляет вызов в очередь продаж, первой или второй линии поддержки. |
| **Продолжение разговора** | Оператор принимает вызов в браузере и видит сводку, стенограмму, результаты проверок и данные найденного счёта. Он может продолжить с последнего уточнения. |

Руководитель видит CRM, очередь, историю звонков, обращения и аналитику команды. После завершения звонка оператор на смене сразу доступен для следующего вызова. Если телефонный канал исчез, Voice сверяет состояние с Asterisk и освобождает зависшее назначение.

На стенде используются учебные данные CRM. Для самостоятельной проверки контекста в локальном кабинете откройте лицевой счёт **100042** и звонок **call_1042**. В карточке звонка есть сводка, реплики и связанное обращение **T-1042**.

## Как устроена система

```mermaid
flowchart LR
    P["Телефон абонента"] --> A["Asterisk · SIP / ARI"]
    A <--> V["Voice · Python"]
    V <--> Y["Yandex AI Studio · Realtime"]
    V <--> C["FastAPI · CRM и Contact Center"]
    C <--> D[("SQLite")]
    C <--> W["Кабинеты · React / TypeScript"]
    V <-->|"Аудио оператора"| W
```

| Модуль | Ответственность |
| --- | --- |
| [Voice](voice/) | Голосовой диалог, проверка CRM через инструменты и передача аудио оператору. |
| [Core](backend/) | Клиенты и счета, события звонков, назначения, обращения и REST/SSE API. |
| [Frontend](frontend/) | Рабочее место оператора, кабинет руководителя, история и аналитика. |

## Запуск и документация

<details>
<summary>Запустить локальный кабинет</summary>

Понадобятся Python 3.11+ и Node.js 20.19+ или 22.12+. Из корня репозитория запустите API с учебной базой.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r backend/requirements.txt
IRIS_DEMO=1 DATABASE_PATH=backend/iris-demo.sqlite3 \
  .venv/bin/python -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000
```

В PowerShell используйте `.venv/Scripts/python.exe` и задайте `IRIS_DEMO` и `DATABASE_PATH` через `$env:` перед запуском API.

Во втором терминале соберите и запустите кабинет.

```bash
cd frontend
npm ci
npm run build
npm run preview -- --host 127.0.0.1 --port 5173
```

Учебные учётные записи — `manager` / `iris-manager` и `operator` / `iris-operator`. [Локальный вход](http://127.0.0.1:5173/login) · [Swagger](http://127.0.0.1:8000/api/docs)

</details>

<details>
<summary>Запустить тесты</summary>

Из корня репозитория установите зависимости Voice и запустите тесты Python. Браузерные сценарии используют запущенный кабинет с отдельной учебной базой.

```bash
.venv/bin/python -m pip install -r voice/requirements.txt
PYTHONPATH=backend .venv/bin/python -m unittest discover -s backend/tests -v
PYTHONPATH=voice/app .venv/bin/python -m unittest discover -s voice/tests -v
cd frontend
npm exec playwright install chromium
npm run test:e2e
```

[Настройка браузерных тестов](frontend/README.md)

</details>

[Архитектура](docs/ARCHITECTURE.md) · [Подключение телефонии](docs/VOICE_CORE_INTEGRATION.md) · [Миграция SQLite](docs/DATA_MODEL.md#миграция-sqlite) · [Роли](docs/ROLE_PERMISSIONS.md) · [OpenAPI](contracts/openapi.json)

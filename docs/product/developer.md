# Руководство разработчика IRIS

## Локальный запуск

Для разработки кабинетов нужны Python 3.11+ и Node.js ^20.19 или 22.12+. Из корня репозитория выполните команды PowerShell в первом терминале. Номера портов приведены как пример. Проверьте, что порты свободны и отличаются от портов других worktree.

~~~powershell
python -m venv .venv
& ./.venv/Scripts/python.exe -m pip install -r backend/requirements.txt
$env:DATABASE_PATH = Join-Path $PWD 'backups/local-core.sqlite3'
$env:IRIS_DB_PATH = Join-Path $PWD 'backups/local-voice.sqlite3'
$env:IRIS_DEMO = '1'
& ./.venv/Scripts/python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 18080
~~~

Во втором терминале из корня репозитория выполните команды ниже.

~~~powershell
Set-Location frontend
npm ci
$env:IRIS_API_TARGET = 'http://127.0.0.1:18080'
npm run dev -- --host 127.0.0.1 --port 15173 --strictPort
~~~

Откройте `http://127.0.0.1:15173/login`. В учебном режиме используйте `operator / iris-operator` и `manager / iris-manager`. Проверьте карточки `100042`, `call_1042` и `T-1042`. Swagger доступен по `http://127.0.0.1:18080/api/docs`. При работе в Bash используйте `.venv/bin/python` и `export` для переменных окружения. Для локального интеграционного запуска Voice используйте его собственную SQLite, свободные порты, `IRIS_CORE_URL` текущего Core и локальный сервисный токен. [Требования веб-клиента](../../frontend/package.json) · [Демо-данные](../../backend/app/core/operations_seed.py)

## Точки входа

| Задача | Где смотреть |
| --- | --- |
| Добавить или проверить маршрут | Регистрация роутеров, lifespan и диспетчер в [backend/app/main.py](../../backend/app/main.py). Роутеры и Pydantic-схемы в [backend/app/api](../../backend/app/api/). |
| Проследить данные CRM и звонка | [CRM](../../backend/app/core/crm.py), [приём звонка](../../backend/app/core/call_ingest.py), [модели операций](../../backend/app/core/operations_models.py) и [инициализация](../../backend/app/core/contact_center/initialize.py). |
| Разобрать назначения, навыки и синхронизацию | [Сервис Contact Center](../../backend/app/core/contact_center/service.py), [операции](../../backend/app/core/operations.py), [Voice API](../../backend/app/api/contact_center_voice.py) и [клиент Core](../../voice/app/core_client.py). |
| Проверить роли и пользовательскую сессию | [Авторизация](../../backend/app/auth/__init__.py), [браузерный оператор](../../backend/app/api/operator.py) и [аудиопрокси](../../backend/app/api/operator_audio.py). |
| Найти экран и обновление данных | [Роутинг React](../../frontend/src/app/main.tsx), [ролевые рабочие места](../../frontend/src/workspaces/), [события](../../frontend/src/hooks/use-live-events.ts) и [HTTP-клиент](../../frontend/src/api/client.ts). |
| Изменить поведение агента или источник данных | [Контекст и инструменты](../../voice/app/call_context.py), [голосовой мост](../../voice/app/realtime_bridge.py), [локальный бэкенд](../../voice/app/db_backend.py) и [каталог](../../voice/app/sales.py). |

При расширении жизненного цикла проверяйте согласованность связки «звонок → очередь → назначение → команда». Повторные события и параллельные запросы используют сохранённые идентификаторы, проверки текущего состояния и транзакции. Для новой операции с персональными данными проверьте обе операторские поверхности и SSE. При изменении схемы проверьте новый и существующий файлы SQLite через инициализатор на копии. [Архитектура](architecture.md) · [Контракты](integrations.md)

## Проверка изменений

~~~powershell
& ./.venv/Scripts/python.exe -m pip install -r voice/requirements.txt
$env:DATABASE_PATH = Join-Path $PWD 'backups/test-core.sqlite3'
$env:IRIS_DB_PATH = Join-Path $PWD 'backups/test-voice.sqlite3'
$env:PYTHONPATH = 'backend'
& ./.venv/Scripts/python.exe -m unittest discover -s backend/tests -v
$env:PYTHONPATH = 'voice/app'
& ./.venv/Scripts/python.exe -m unittest discover -s voice/tests -v
Set-Location frontend
npm run build
~~~

Для браузерного прогона запустите Core с `IRIS_DEMO=1`, новой учебной SQLite и отдельным локальным `IRIS_VOICE_TOKEN`. Запустите Vite с `IRIS_API_TARGET` текущего Core или используйте `npm run preview -- --host 127.0.0.1 --port 15173 --strictPort` после сборки. В терминале тестов укажите `IRIS_E2E_URL=http://127.0.0.1:15173`, `IRIS_E2E_WRITE=1` и одинаковое с Core значение в `IRIS_E2E_VOICE_TOKEN`. Выполните `npm exec playwright install chromium` и `npm run test:e2e`. При наличии Edge можно задать `IRIS_BROWSER_CHANNEL=msedge`. Тесты с мутациями меняют учебную базу, поэтому полный повтор начинайте с нового файла. [Браузерные тесты](../../frontend/README.md)

Тесты Core покрывают роли, CRM, обращения, маршрутизацию и сохранение состояния. Тесты Voice проверяют диалоговые сценарии, согласие, каталог, работу моста и восстановление через тестовые двойники. Playwright проверяет кабинеты и эмулирует события Voice через FastAPI. Двустороннее реальное аудио проверяется отдельным звонком через настроенные Asterisk и Yandex. [Тесты Core](../../backend/tests/) · [Тесты Voice](../../voice/tests/) · [Сценарии кабинетов](../../frontend/e2e/) · [Проверка телефонии](../VOICE_CORE_INTEGRATION.md#сквозная-проверка-с-телефонией)

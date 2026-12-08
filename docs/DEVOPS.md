# Сборка, развёртывание и откат IRIS

## Результаты аудита

| Наблюдение | Изменение |
| --- | --- |
| Backend, Voice и Frontend проверялись отдельными локальными командами. | GitHub Actions запускает проверки на push и pull request. Успешный прогон для push публикует архив выпуска в Artifacts. |
| Python разрешал транзитивные зависимости при каждой установке. | Для выпуска фиксируются версии и SHA-256 колёс CPython 3.14 на Linux x86_64. Frontend собирается через `npm ci`. |
| Снимок VPS описывает компоненты, а способ воспроизведения выпуска из Git отсутствовал. | Архив содержит три образа одного коммита, ID образов, SHA-256 файлов и конфигурацию Compose. Один архив переносится между окружениями. |
| Voice привязывает RTP и браузерное аудио к loopback. Core и Voice используют отдельные SQLite. | На Linux Compose использует сеть хоста, а HTTP-сервисы слушают loopback. Обе базы копируются перед переключением. |
| Backend проверяет схему существующей SQLite при запуске. | Оператор заранее проверяет совместимость схемы. При сбое запуска скрипт восстанавливает прежнюю версию и её конфигурацию. |

Аудит опирается на исходный код и задокументированный снимок стенда от 29 ноября 2026 года. [Снимок VPS](VPS_SNAPSHOT.md) · [Схема и миграция SQLite](DATA_MODEL.md#миграция-sqlite)

## GitHub Actions

- **Backend and Voice** сверяет прямые требования с lock-файлом, проверяет зависимости через `pip check` и `pip-audit`, проверяет код Ruff и запускает оба набора unittest.
- **Frontend** устанавливает зависимости из lock-файла, проверяет их через `npm audit` с порогом high, проверяет типы и собирает Vite.
- **Release build and browser tests** собирает образы и проверяет установку, ошибку обновления и откат в отдельном проекте Compose. Затем Playwright работает через nginx с учебной SQLite, включая сценарии записи и синтетические события Voice. Для диагностики сбоев сохраняются отчёты Playwright. Успешный push даёт артефакт `iris-linux-amd64-<commit>` на 30 дней.

Скачайте артефакт успешного прогона выбранного коммита и распакуйте его в отдельный каталог. Сверьте полный SHA прогона со значением файла `revision`. SHA-256 в манифесте проверяет целостность файлов. Подлинность архива определяется его происхождением из выбранного прогона GitHub Actions.

Для локальной сборки используйте Linux x86_64, Node.js 24.19.0, Docker и чистый checkout выбранного коммита. Исходники образов берутся из Git, а `frontend/dist` создаётся из того же checkout.

```bash
(cd frontend && npm ci && npm run build)
bash scripts/build-release.sh .test-data/release
(cd .test-data/release && sha256sum -c SHA256SUMS)
```

При обновлении Python-зависимостей обновите прямые требования в `backend/requirements.txt` и `voice/requirements.txt`. В CPython 3.14 на Linux x86_64 создайте отчёт командой `python -m pip install --dry-run --ignore-installed --only-binary=:all: --report iris-lock.json -r backend/requirements.txt -r voice/requirements.txt`. Перенесите в `deploy/requirements.lock` отсортированные записи `name==version --hash=sha256:<digest>` из полей `metadata` и `download_info.archive_info.hashes.sha256`. Базовые образы и GitHub Actions зафиксированы по SHA в Dockerfile и workflow.

## Подготовка отдельного стенда

Понадобятся Linux x86_64, Docker Engine, Docker Compose 2.30+ для `env_file: format: raw` и Python 3.11+ на хосте. Команды используют Docker Engine без преобразования UID и доступ администратора к Docker и файлам SQLite.

```bash
sudo install -d -m 0700 /srv/iris-staging /etc/iris-staging
sudo install -d -m 0700 -o 10001 -g 10001 \
  /srv/iris-staging/data/core /srv/iris-staging/data/voice
sudo install -m 0600 deploy/stack.json.example /etc/iris-staging/stack.json
sudo install -m 0600 deploy/backend.env.example /etc/iris-staging/backend.env
sudo install -m 0600 deploy/voice.env.example /etc/iris-staging/voice.env
```

- В `stack.json` задайте уникальное имя проекта и три свободных loopback-порта. Используйте один каталог данных на проект. Значение `voice: false` запускает кабинет и API. Значение `voice: true` включает Voice и браузерное аудио.
- В `backend.env` задайте параметры Core. Для учебного HTTP-стенда используйте `IRIS_DEMO=1` и `IRIS_SECURE_COOKIE=0`. Для рабочего окружения используйте `IRIS_DEMO=0`, `IRIS_SECURE_COOKIE=1`, HTTPS и рабочие учётные записи. При задании пароля оператора через окружение ID должен принадлежать существующему сотруднику базы.
- Для Voice заполните ARI и Yandex в `voice.env` и укажите одинаковый `IRIS_VOICE_TOKEN` в обоих файлах. Используйте формат `ИМЯ=значение` без внешних кавычек. При необходимости положите JSON каталога и покрытия рядом с env-файлами и задайте путь вида `/config/voice-catalog.json`. Asterisk работает на том же Linux-хосте, поскольку RTP направляется на loopback. [Настройки Asterisk и Voice](VOICE_CORE_INTEGRATION.md)
- Внешний HTTPS-прокси направляйте на `web_port`. Прокси передаёт исходный `Host`, задаёт `X-Forwarded-Proto: https`, поддерживает WebSocket Upgrade и отключает буферизацию SSE. Проверка готовности Voice подтверждает доступность локального аудиослушателя. SIP, ARI, Yandex и сквозное аудио проверяются тестовым звонком на отдельном стенде.

Для переноса данных остановите процессы записи и поместите согласованные копии SQLite в `data/core/core.sqlite3` и `data/voice/voice.sqlite3`. Выставьте владельца `10001:10001` у файлов. Рабочие базы, параметры подключения и резервные копии храните с ограниченным доступом. [Миграция и проверка схемы](DATA_MODEL.md#миграция-sqlite)

## Выпуск и восстановление

Используйте `scripts/deploy.py` из проверенного checkout. Для обновления телефонии выберите окно обслуживания и дождитесь завершения активных звонков. Проверьте выпуск на копии схемы целевого окружения перед переключением.

```bash
sudo python3 scripts/deploy.py --root /srv/iris-staging deploy /path/to/release \
  --config /etc/iris-staging
sudo python3 scripts/deploy.py --root /srv/iris-staging status
```

Скрипт блокирует параллельные операции внутри каталога окружения, сверяет SHA-256 и ID загруженных образов, сохраняет конфигурацию запуска и проверяет Compose. Затем он останавливает прежний стек, резервирует существующие SQLite с `PRAGMA quick_check` и ждёт готовности компонентов. Во время переключения будет перерыв. Если запуск завершается ошибкой, скрипт останавливает неудачный выпуск и запускает предыдущий с его конфигурацией.

После успешного выпуска явный откат переключает на прежний комплект образов и конфигурации. При прерванной операции `recover` возвращает последнее успешное состояние. Храните каталоги `releases/`, `configs/` и `backups/` с ограниченным доступом до конца окна отката. Снимки конфигурации могут содержать прежние ключи.

```bash
sudo python3 scripts/deploy.py --root /srv/iris-staging rollback
sudo python3 scripts/deploy.py --root /srv/iris-staging recover
```

Автоматическое восстановление и команда `rollback` используют текущие данные. При несовместимой схеме восстановите нужную пару SQLite из одного каталога `backups/sqlite-*`. Сначала остановите все процессы записи, отложите текущие SQLite вместе с `-wal` и `-shm` и скопируйте резервные файлы с владельцем `10001:10001`. Если `status` показывает `pending`, запустите `recover`. Для завершённого выпуска используйте `rollback`. Восстановление SQLite возвращает данные к моменту резервного копирования.

## Автодеплой из main

После обновления `main` GitHub Actions запускает тесты и собирает релиз. Задача деплоя берёт архив этого же коммита после успешного прогона. PR, теги и обновления других веток проходят CI без подключения к серверу. Задача пропускает релиз, если перед отправкой обнаруживает более свежий коммит в `main`. При переключении Core и Voice на новый выпуск будет перерыв в работе.

1. Подготовьте рабочий Compose-стек по инструкции выше и сначала установите проверенный релиз вручную. Используйте его фактические каталоги данных и конфигурации. Примеры путей — `/srv/iris-production` и `/etc/iris-production`. При переносе с systemd или другой установки сначала проверьте работу на отдельном стенде.
2. Установите `scripts/deploy.py` из проверенного коммита в `/usr/local/lib/iris/deploy.py` с владельцем `root` и режимом `0755`. Создайте отдельную пару SSH-ключей для GitHub Actions. В `authorized_keys` пользователя, который обслуживает Compose-стек, добавьте публичный ключ с ограничением на одну команду. Подставьте действующие пути и публичный ключ в строку ниже.

~~~text
restrict,command="/usr/bin/python3 /usr/local/lib/iris/deploy.py --root /srv/iris-production receive --config /etc/iris-production" ssh-ed25519 <public-key>
~~~

3. В GitHub создайте окружение `production` с разрешением деплоя только из ветки `main`. Добавьте секреты `IRIS_DEPLOY_SSH_TARGET` для адреса вида `user@host`, `IRIS_DEPLOY_SSH_KEY` для закрытого ключа этой пары и `IRIS_DEPLOY_SSH_KNOWN_HOSTS` для проверенной строки `known_hosts`. При нестандартном порте задайте переменную окружения GitHub `IRIS_DEPLOY_SSH_PORT`. Укажите тот же порт в записи `known_hosts`.
4. После слияния в `main` откройте запуск Actions для коммита и проверьте результат задачи **Deploy main to the IRIS server**. На сервере `sudo python3 /usr/local/lib/iris/deploy.py --root /srv/iris-production status` выводит активную ревизию в `current.revision`.

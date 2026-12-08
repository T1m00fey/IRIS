# Технический мониторинг IRIS

Prometheus хранит метрики, Node Exporter собирает ресурсы Linux-хоста, Blackbox Exporter проверяет доступность сервисов по HTTP, TCP или TLS, Alertmanager группирует сбои и отправляет уведомления в один webhook. Prometheus даёт графики по PromQL и список активных правил. Для JSON-журналов достаточно journald с существующей ротацией.

| Сигнал | Источник | Как читать |
| --- | --- | --- |
| Доступность Core и SQLite | `GET /health` | Успешный HTTP 200 проверяет ответ Core и запрос к БД. |
| Доступность веб-кабинета, Voice, Asterisk и внешних адресов | Blackbox и локальный список целей | `probe_success` и `probe_duration_seconds`. TCP и TLS измеряют доступность транспорта. |
| CPU, RAM, диски | Node Exporter | Загрузка CPU по доле времени вне idle, доступная RAM, доступное место на записываемых файловых системах. |
| Задержки API, 4xx, 5xx, сбои потоков | Точка запуска `monitoring.core` | Замер до HTTP-заголовков, включая SSE. Сбои после заголовков считаются отдельно. Метки содержат шаблон маршрута, метод и класс статуса. |
| Активные звонки, глубина и время ожидания, подключения и смены операторов | Экспортёр SQLite | `iris_calls` учитывает `ringing` и `active`. Очередь разбита по отделам и состояниям. `connected` соответствует подтверждённому подключению в Core. Присутствие отражает статус сотрудника на смене в Core. |
| Операции с внешними сервисами | `IntegrationMetrics` | Счётчики исходов, гистограмма длительности, отметка времени и результат явной проверки готовности. Порядок подключения в Voice описан в [интеграционном плане](INTEGRATION.md). |

## Локальный запуск

Команды рассчитаны на Bash и запускаются из корня отдельного worktree. Используйте выделенное окружение Python, синтетические базы и свободные порты из таблицы. Инструменты мониторинга запускаются отдельно от приложения. Для текущего набора конфигураций проверены Prometheus 3.5.1, Alertmanager 0.28.1 и Blackbox Exporter 0.27.0.

```bash
mkdir -p monitoring/local
python3 -m venv .venv-observability
.venv-observability/bin/python -m pip install -r backend/requirements.txt -r monitoring/requirements.txt
export PYTHONPATH="$PWD/backend"
export DATABASE_PATH="$PWD/monitoring/local/core.sqlite3"
export IRIS_DB_PATH="$PWD/monitoring/local/voice.sqlite3"
export IRIS_CONTACT_CENTER=1 IRIS_DEMO=1
export IRIS_API_TARGET=http://127.0.0.1:19680 IRIS_E2E_URL=http://127.0.0.1:19682
export IRIS_CORE_URL="$IRIS_API_TARGET" IRIS_BROWSER_AUDIO_PORT=19681
umask 077
# Создать общий ключ для call_ref при первом запуске стенда.
test -e monitoring/local/call-key.bin || openssl rand -out monitoring/local/call-key.bin 32
# Создать пустые списки для первого запуска. Заполнить нужными целями по примерам config/*.example.yml.
test -e monitoring/local/probes.yml || printf '%s\n' '[]' > monitoring/local/probes.yml
test -e monitoring/local/voice-metrics.yml || printf '%s\n' '[]' > monitoring/local/voice-metrics.yml
```

Запустите команды в отдельных терминалах с тем же окружением. Node Exporter запускается на Linux-хосте, ресурсы которого измеряются. На Windows можно проверить остальные процессы и правила на синтетических метриках Node Exporter.

| Порт loopback | Команда |
| --- | --- |
| 19680, 19701 | `.venv-observability/bin/python -m monitoring.core --correlation-key-file monitoring/local/call-key.bin` |
| 19702 | `.venv-observability/bin/python -m monitoring.sqlite_exporter --db "$DATABASE_PATH"` |
| 19703 | `blackbox_exporter --config.file=monitoring/config/blackbox.yml --web.listen-address=127.0.0.1:19703` |
| 19704 | `node_exporter --web.listen-address=127.0.0.1:19704 --collector.disable-defaults --collector.cpu --collector.meminfo --collector.filesystem` |
| 19705 | `prometheus --config.file=monitoring/config/prometheus.yml --web.listen-address=127.0.0.1:19705 --storage.tsdb.path=monitoring/local/prometheus --storage.tsdb.retention.time=7d --storage.tsdb.retention.size=1GB` |
| 19706 | `alertmanager --config.file=monitoring/config/alertmanager.yml --web.listen-address=127.0.0.1:19706 --storage.path=monitoring/local/alertmanager --cluster.listen-address=` |
| 19707 | Метрики Voice после подключения. Заполните `monitoring/local/voice-metrics.yml`. |

Для доставки уведомлений сохраните URL приёмника в `monitoring/local/webhook-url.txt` с доступом для процесса Alertmanager. Используйте адрес без секретов, включая путь и параметры. Alertmanager может указать URL в журнале ошибок доставки. Если требуется авторизация, добавьте `http_config.authorization.credentials_file` в локальную конфигурацию Alertmanager и храните токен в отдельном защищённом файле. Формат тела соответствует Alertmanager webhook. Используйте стабильные технические значения `instance` и `service` в файлах целей. Адреса проб должны быть без токенов, учётных данных и параметров абонентов. Метрики, Prometheus, Alertmanager и Blackbox остаются на loopback. Доступ к их интерфейсам предоставляется через управляемый канал, например SSH-туннель.

Экспортёр читает Core SQLite в режиме `mode=ro`. Для WAL ему нужен доступ к актуальным `-wal` и `-shm`. Используйте выделенный процесс на том же хосте и контролируемые права чтения. При ошибке чтения или несовместимой схеме `iris_cc_snapshot_up` становится `0`, а агрегаты исчезают из ответа экспортёра. Штатный результат содержит нули для пустых очередей. Настроенные вне списка отделы сводятся в `other`, чтобы сохранить ограниченный набор меток.

## Разбор оповещений

| Сигнал | Первый шаг |
| --- | --- |
| Scrape или проба недоступны | Откройте `/targets` в Prometheus. Проверьте состояние процесса и исходную цель. Для Core проверьте ответ `/health`. |
| SQLite не отдаёт снимок | Проверьте путь, права на файлы и текущую версию схемы Core. |
| Задержка, 5xx или сбои SSE | Сгруппируйте запросы по `route` и `status_class`, найдите записи Core за тот же интервал. |
| Очередь растёт или стареет | Сверьте состояния `waiting`, `offered` и `connecting` с назначениями и доступными операторами. |
| Ошибка интеграции | Проверьте транспортную пробу, свежесть проверки готовности и частоту исходов `failed`, `timeout` и `unavailable`. |
| Ошибка доставки | Проверьте статусы Prometheus и Alertmanager, доступность приёмника и права на файл URL. Полную потерю хоста обнаруживает внешний heartbeat. |

Пороги в `config/alerts.yml` рассчитаны на пилот. Среди них p95 выше 750 мс, более 5% API-ответов 5xx, ожидание подключения свыше 120 с и 27 одновременных звонков при исходной оценке в 30 линий. Правила API учитывают минимальный объём запросов. Alertmanager отправляет уведомление после 30 секунд группировки и сообщает о восстановлении. Сверьте пороги с нагрузочным тестом и зафиксируйте рабочие значения в конфигурации стенда.

```bash
.venv-observability/bin/python -m unittest discover -s monitoring/tests -v
promtool check config monitoring/config/prometheus.yml
promtool test rules monitoring/tests/alerts.test.yml
amtool check-config monitoring/config/alertmanager.yml
blackbox_exporter --config.file=monitoring/config/blackbox.yml --config.check
```

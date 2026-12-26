# Архитектура l2tool

Документ описывает устройство сервиса целиком: точки входа, слои, потоки
данных, хранилища и модель безопасности. Схемы выполнены в Mermaid и
рендерятся на GitHub. При изменении архитектуры обновляйте этот файл вместе
с кодом.

## 1. Общий контекст

l2tool — локальный инструмент специалиста L2-поддержки. Он разбирает текст
заявки, нормализует телефоны, даты и регион, а затем собирает готовые ссылки
на Grafana и OpenSearch. Ключевая особенность: **сам инструмент не ходит в
Grafana и OpenSearch по API** — он только формирует URL; переход выполняет
браузер пользователя с его же правами и куками.

```mermaid
flowchart LR
    user(["Специалист L2"])

    subgraph local["Локальный компьютер специалиста"]
        browser["Браузер<br/>127.0.0.1:8765"]
        webapp["webapp.py<br/>FastAPI + uvicorn"]
        store["Локальные данные:<br/>config.toml · diagnostic_sources.json"]
    end

    subgraph obs["Observability-стенд (внутренний)"]
        grafana["Grafana<br/>дашборды + Explore / Loki"]
        opensearch["OpenSearch Dashboards<br/>Discover"]
    end

    user -->|"вставляет текст заявки"| browser
    browser -->|"HTTP только localhost"| webapp
    webapp --> store
    browser -.->|"переход по сформированной ссылке"| grafana
    browser -.->|"переход по сформированной ссылке"| opensearch
```

## 2. Слои и компоненты

Код разделён на три слоя. `core/` — доменная логика (разбор заявки, время,
экспорт), `services/` — сборка URL под конкретную платформу,
`modules/` — диагностические запросы: что и по каким полям искать в каждом
сервисе. Веб-слой не зависит от реализации сервисов: модули приходят через
реестр `services/registry.py`, а диагностику заявки выполняет
`core/runner.py` (`run_ticket`, `run_call_history`). Каталог сервисов читает
одни и те же пользовательские блоки из `core/dynamic_sources.py`:
динамическая конфигурация приоритетна, статические модули — фолбэк для
сервисов, которых в ней нет.

```mermaid
flowchart TB
    subgraph entries["Точка входа"]
        webapp["webapp.py<br/>веб-интерфейс (FastAPI, port 8765)"]
    end

    subgraph core["core/ — доменная логика"]
        direction TB
        runner["runner.py<br/>диагностика заявки: каталог сервисов,<br/>run_ticket · run_call_history"]
        parser["parser.py + ticket_fields.py<br/>разбор полей заявки"]
        timetz["timezones.py + time_windows.py<br/>регион → таймзона · UTC-окна"]
        products["products.py<br/>встроенные продукты + каталог<br/>из diagnostic_sources.json"]
        dynamic["dynamic_sources.py<br/>пользовательские блоки<br/>diagnostic_sources.json, схема v2<br/>+ core/source_backups.py — копии"]
        caseexp["case_summary.py<br/>сводка кейса и форматтеры полей"]
        pdiag["parser_diagnostics.py<br/>проблемы разбора заявки"]
        lostcore["lost_calls_table.py<br/>очистка выгрузок + ссылки"]
        callhist["call_history.py<br/>история звонков из баланса:<br/>парсер, группировка переадресаций,<br/>контекст звонка для модулей"]
        config["config.py<br/>чтение config.toml"]
    end

    subgraph services["services/ — сборка URL по платформам"]
        registry["registry.py<br/>реестр 11 сервисов"]
        grafanaurl["grafana.py<br/>слияние параметров дашборда"]
        lokiurl["loki_explore.py<br/>Grafana Explore URL"]
        osurl["opensearch.py<br/>Discover URL, периоды поиска"]
    end

    subgraph modules["modules/ — 11 диагностических модулей"]
        primary["zapis · sip_stack · bff · secretary<br/>myconnect · myconnect_call · noise"]
        recording["recording_mgw · recording_vss_crs<br/>recording_crs · recording_collector<br/>требуют call UUID"]
    end

    webapp --> runner
    webapp --> dynamic
    webapp --> lostcore
    webapp --> caseexp
    runner --> parser
    runner --> pdiag
    runner --> dynamic
    runner --> registry
    runner --> callhist
    parser --> timetz
    dynamic --> products
    dynamic --> osurl
    registry --> primary
    primary --> grafanaurl
    primary --> lokiurl
    primary --> osurl
    recording --> lokiurl
    lokiurl --> config
    osurl --> config
    grafanaurl --> config
    lostcore --> primary
```

## 3. Разбор заявки (core/parser.py)

Парсер превращает произвольный текст заявки в словарь контекста `ctx`, на
котором работают все модули. Поля извлекаются построчными регулярками из
`ticket_fields.py`; номера нормализуются к формату `7XXXXXXXXXX`; даты и
времена поддерживаются в нескольких форматах, включая русские месяцы и
компактные даты `ddMMyyyy`.

```mermaid
flowchart TB
    text["Текст заявки"] --> fields["extract_ticket_fields<br/>8 полей: phone_a · phone_b · msisdn<br/>event_datetime · event_date · event_time<br/>region · submitted_at"]
    fields --> phones["Нормализация номеров<br/>10 цифр → 7… · 8… → 7…<br/>частичный номер 7XXX…<br/>«не указан» / «все» → пусто"]
    fields --> dates["Даты и время<br/>dd.mm.yyyy · диапазоны дат<br/>«12 марта 2026» · ddMMyyyy<br/>с HH:ММ до HH:ММ · несколько времён"]
    phones --> scope["Классификация<br/>общая проблема: «вчера», «все время»<br/>→ прошлый день 08:00–20:00"]
    dates --> scope
    fields --> submitted["submitted_at (МСК) → локальная дата<br/>для заявок «только время»"]
    submitted --> ctx["ctx: нормализованные поля,<br/>event_datetimes[], event_time_range,<br/>problem_scope, region"]
    ctx --> tz["timezones.resolve_timezone(region)<br/>≈80 регионов России → IANA-зона<br/>по умолчанию Europe/Moscow"]
```

Результаты разбора проверяются `core/parser_diagnostics.py`: нераспознанные
номера и даты становятся проблемами разбора (заявка без корректных полей не
доходит до сборки ссылок).

## 4. Поток веб-диагностики `/analyze`

Веб-форма отправляет текст заявки, продукт и окно поиска. Дальше развилка:
если для продукта созданы пользовательские блоки (`diagnostic_sources.json`),
работает динамический конструктор; иначе — статический профиль из
`config.toml` через модули.

```mermaid
sequenceDiagram
    participant B as Браузер
    participant W as webapp.py
    participant P as core/parser.py
    participant D as core/dynamic_sources.py
    participant G as core/runner.run_ticket
    participant M as modules/*

    B->>W: POST /analyze (текст, продукт, окно, правки, CSRF)
    W->>W: validate_csrf · parse_window · validate_product
    alt есть пользовательские блоки (is_managed)
        W->>G: run_ticket(parse_text с правками полей)
        G->>P: parse + таймзона + диагностика полей
        G-->>W: ctx (ошибки разбора → failed)
        W->>D: build_product_links(product, "number", ctx)
        D-->>W: ссылки, названия, ошибки блоков
    else статический профиль config.toml
        W->>G: run_ticket(open=модули продукта)
        G->>P: parse + таймзона + диагностика полей
        G->>M: build(ctx) для каждого модуля
        M-->>G: готовые URL
        G-->>W: RunResult(status: success/partial/failed)
    end
    W-->>B: index.html: поля, предупреждения, ссылки,<br/>формы правок и UUID-этапа
```

## 5. Динамические источники (конструктор блоков)

Страница «Настройки источников» — полноценный редактор источников диагностики:
блоки и сами продукты добавляются, изменяются, включаются/выключаются,
дублируются и удаляются с сайта. Блок собирается из одной вставленной ссылки:
ссылка классифицируется по платформе, в ней находится пример номера или UUID,
и сохраняется стратегия подстановки.

```mermaid
flowchart TB
    form["Форма блока:<br/>название · продукт · уровень<br/>пример ссылки · значение-пример<br/>окно в минутах"] --> validate["validate_source"]

    subgraph classify["Классификация ссылки"]
        platform{"Что в ссылке?"}
        os["OpenSearch Discover<br/>извлечь indexPattern из фрагмента"]
        dash["Grafana дашборд<br/>путь /d/… или /d-solo/…"]
        explore["Grafana Explore<br/>параметры panes / left (JSON)"]
    end

    validate --> platform
    platform -->|indexPattern найден| os
    platform -->|/d/ в пути| dash
    platform -->|"panes / left"| explore

    subgraph strategy["Стратегия подстановки — _detect_samples"]
        s1["raw — полный номер 7XXXXXXXXXX"]
        s2["national — номер без семёрки"]
        s3["hash16 — sha256-хеш, первые 16 знаков"]
        s4["uuid — UUID целиком"]
        s5["compact_uuid — UUID без дефисов"]
    end

    os --> strategy
    dash --> strategy
    explore --> strategy
    strategy --> preview["Предпросмотр (/settings/source/preview):<br/>тестовый номер или UUID + «сегодня»<br/>итоговая ссылка без записи в файл"]
    strategy --> store["diagnostic_sources.json, схема v2<br/>атомарная запись, права 0600<br/>повреждённый блок → понятная ошибка"]

    subgraph runtime["При диагностике: build_source_links"]
        numbers["уровень number:<br/>1 слот → ссылка на каждый номер заявки<br/>2 слота → номера А и Б"]
        uuids["уровень uuid:<br/>замена примера на UUID звонка"]
        timerange["временной диапазон:<br/>Grafana — UTC-окна из заявки<br/>OpenSearch — Europe/Moscow ± минуты блока<br/>range_from/range_to (now-…) — буквально"]
    end

    store --> numbers
    store --> uuids
    numbers --> timerange
    uuids --> timerange
    timerange --> links["Готовые ссылки продукта<br/>порядок = порядок блоков в файле,<br/>выключенные блоки пропускаются"]
```

### Схема v2: каталог продуктов

`diagnostic_sources.json` хранит каталог продуктов и блоки:

```json
{
  "version": 2,
  "products": [
    {"key": "recording", "title": "Запись", "color": "green", "builtin": true, "managed": true},
    {"key": "zapis-msk", "title": "Запись МСК", "color": "violet"}
  ],
  "sources": [{"id": "…", "name": "BFF", "product": "zapis-msk", "level": "number",
                "enabled": true, "example_url": "…", "replacements": "…",
                "range_from": "now-5d", "range_to": "now", "…": "…"}],
  "call_history": {"secretary_numbers": ["79991230999"]}
}
```

- Пять встроенных продуктов (`core/products.py`) — значения по умолчанию, когда
  файла нет; после загрузки каталог читается из файла. Ключ встроенного
  продукта изменить нельзя — на него ссылается статический профиль и README.
- `builtin: true` + `managed: true` — продукт переведён с профиля `config.toml`
  на динамические блоки (первый блок переключает автоматически). Пользовательский
  продукт без `builtin` работает только через блоки — статических модулей у него
  нет.
- Удаление продукта запрещено, пока у него есть блоки; каталог и блоки можно
  восстановить созданием продукта с тем же ключом.
- Старый файл версии 1 (`managed_products: [строки]`) открывается без правки:
  миграция v1 → v2 происходит в памяти при чтении и сохраняется в файл при
  первом изменении.

### Операции над блоками и продуктами

- `enabled` — выключенный блок остаётся в настройках (приглушён, бейдж
  «Выключен»), но не участвует в диагностике. Переключение одним кликом; для
  продукта — «включить все / выключить все».
- Порядок блоков (кнопки «Выше/Ниже» в пределах продукта и уровня) задаёт
  порядок ссылок в результатах; «Дублировать» создаёт копию «… (копия)» с новым
  id сразу под оригиналом.
- Предпросмотр: поле «тестовый номер или UUID» в каждой форме блока показывает
  итоговую ссылку с подстановкой и текущим временем до сохранения; ошибки
  подстановки видны сразу.
- Перенос из `config.toml` (односторонний мост для перехода со статического
  профиля на блоки): каждый
  `[services.<имя>]` с заполненным `url` становится блоком выбранного продукта
  (уровень number, стратегия определяется автоматически; поле «номер из ваших
  ссылок» помогает распознать хеш). Ссылки, уже существующие в продукте,
  пропускаются; отчёт показывает добавлено / пропущено / ошибки с причинами.
  `config.toml` не переписывается.

### Резервные копии настроек

Перед каждым изменяющим действием (сохранение, удаление, импорт, правка
продуктов, откат) текущий файл копируется в `backups/diagnostic_sources.YYYYMMDD-HHMMSS.json`
(атомарно, 0600; при коллизии секунды — суффикс `-N`). Ротация хранит последние
20 копий. На странице настроек — список копий с датой и числом блоков и кнопка
«Откатиться» с подтверждением; откат сначала сохраняет текущее состояние в
новую копию. Имя копии валидируется по строгому шаблону (защита от path
traversal).

Импорт и экспорт конфигурации: экспорт отдаёт текущий `diagnostic_sources.json`
как скачиваемый файл; импорт валидирует все блоки целиком, добавляет новые и
пропускает точные дубликаты (совпадают название, продукт, уровень и ссылка).

Полный бандл (`core/config_bundle.py`) объединяет все хранилища — блоки,
справочник кодов, ранбук и `config.toml` — в один JSON. При импорте бандла
каждая часть применяется правилами своего одиночного импорта, недостающие
продукты создаются, а заменённый `config.toml` уходит в `backups/`
(`config.toml.YYYYMMDD-HHMMSS.bak`, последние 5). Значения по умолчанию
(окна, продукты форм, лимиты) читаются из секций
`[defaults]` и `[call_history]` через `config.optional_value` —
без них работают встроенные значения.

Проверка ссылок и секретов сосредоточена в `core/url_guard.py` и одинакова
для динамических блоков и статического профиля: URL допускаются только
http(s) и без логина/пароля — это проверяется и при чтении config.toml
(`service_url`, `grafana_find_call_dashboard`, `opensearch.base_url`).
При импорте `config.toml` и бандла отклоняются ключи-секреты (`token`,
`password`, `api_key`…) и параметры ссылок с похожими именами — структурно,
включая percent-кодированное состояние Grafana/OpenSearch во фрагменте.
При выгрузке бандла `config.toml` с секретами в файл не включается, а
сводка состава бандла предупреждает об этом.

## 6. Вторичная диагностика по UUID

После первичной диагностики продукта «Запись», когда UUID звонка уже найден,
запускается отдельный этап. Динамическим продуктам доступны их UUID-блоки;
статическому профилю «Запись» — цепочка модулей Loki.

```mermaid
flowchart TB
    start["POST /secondary<br/>effective_text + call_uuid"] --> kind{Продукт}
    kind -->|"пользовательские блоки"| dyn["build_product_links(level=uuid)<br/>по блокам из diagnostic_sources.json"]
    kind -->|"статический профиль «Запись»"| mode{"Режим"}
    mode -->|mgw| mgw["recording_mgw<br/>unit=mgw.service"]
    mode -->|pipeline| chain["recording_mgw → recording_vss_crs<br/>→ recording_crs → recording_collector"]
    mgw --> loki["loki_explore: строится Explore URL<br/>селектор + фильтр по UUID | json<br/>окно из заявки, иначе последний час"]
    chain --> loki
    dyn --> out["Ссылки второго этапа на странице"]
    loki --> out
```

## 7. Пакетная обработка потерянных звонков

Отдельный сценарий для табличных выгрузок (XLSX, XLSM, CSV, TSV),
доступный из веба (`POST /batch`).

```mermaid
flowchart TB
    input["Таблица с колонками:<br/>Номер пользователя · Номер другой стороны<br/>Старт звонка (UTC) · Продолжительность · Направление"] --> resolve["resolve_headers:<br/>псевдонимы RU/EN, нормализация Ё и пробелов"]
    resolve --> filter["Отбрасывание звонков старше 5 суток (120 ч)"]
    filter --> rows{"Строка корректна?"}
    rows -->|нет| warn["Строка без ссылок + предупреждение в вывод"]
    rows -->|да| links4["Четыре ссылки на строку:<br/>Zapis · SIP stack prod (МСК ± окно,<br/>оба номера: *А* AND *Б* без ведущей 7) · MGW<br/>Calls hash (calls-индекс, хеши А/Б через OR,<br/>период now-1M..now)"]
    links4 --> out["Итоговый XLSX: 5 исходных колонок + 4 ссылки<br/>временный файл, удаление после скачивания"]
    warn --> out
```

Если при построении ссылок обнаружены ошибки, XLSX включает лист
«Предупреждения» с номерами строк исходной таблицы.

### История звонков из истории баланса

Сценарий для текстовой выгрузки внешнего скрипта детализации, доступный из
веба (`POST /call-history`). Ядро — `core/call_history.py`; ссылки строит
`core/runner.run_call_history` тем же механизмом `build_links`, что и
обычную заявку (динамические блоки + статические модули).

```mermaid
flowchart TB
    input["Выгрузка истории баланса"] --> which{"Формат записей?"}
    which -->|"сводный: дата + диапазон (длительность)<br/>и строка «А → Б» / «А → Б ← В (условие)»"| range["Сводный парсер:<br/>А — звонящий, при «← В» звонок<br/>приходит клиенту В по переадресации;<br/>направление «А → Б» — по msisdn,<br/>без него клиент = самый частый участник"]
    which -->|"событийный (прежний скрипт):<br/>заголовок события, стрелка, Duration"| parse["Построчный парсер:<br/>направление по стрелке,<br/>короткие коды (0900) как есть"]
    parse --> fwd{"Строка «Переадресация<br/>по условию …»?"}
    fwd -->|"да"| merge["Ноги в ±5 с схлопываются:<br/>сервисная нога (до или после)<br/>+ входящая нога звонящего<br/>= один входящий звонок"]
    fwd -->|нет| single["Обычный звонок: А/Б по направлению"]
    range --> ctx["call_context: msisdn + А/Б + время, tz МСК"]
    merge --> ctx
    single --> ctx
    ctx --> links["build_links по каждому звонку<br/>(блоки продукта или статика)<br/>метки: цифровой (MyConnect), VoLTE,<br/>условие переадресации, Секретарь"]
    links --> out["Карточки-аккордеоны по звонкам<br/>лимит 50, предупреждения о Loki/msisdn"]
```

Номера Секретаря редактируются на странице настроек (панель «История
звонков · номера Секретаря») и хранятся в `diagnostic_sources.json` в секции
`call_history`; она приоритетнее секции `[call_history]` в `config.toml`,
которая работает, пока на сайте ничего не сохраняли. Экспорт, импорт и
резервные копии переносят секцию вместе с остальной конфигурацией.

## 8. Реестр сервисов и модули

`services/registry.py` сопоставляет ключ сервиса платформе и модулю.
`SEARCH_PERIOD` модуля — период по умолчанию; `minutes_before` / `minutes_after`
из `config.toml` пересчитывают его относительно времени звонка. В динамических
блоках то же делают поля минут, а пара `range_from` / `range_to` (`now`,
`now-5d` …) жёстко задаёт относительный диапазон независимо от заявки
(дашборды Grafana и OpenSearch). Если времени в заявке нет, веб формирует
ссылки с диапазоном из настроек блока и добавляет предупреждение.

| Ключ | Модуль | Платформа | Что ищет | Нужен UUID |
| --- | --- | --- | --- | --- |
| `zapis` | `find_call_in_logs` | Grafana дашборд | звонок по номерам А/Б, пары участников | — |
| `sip_stack` | `sip_stack_opensearch` | OpenSearch | логи SIP stack по `msisdn` | — |
| `bff` | `bff_logs_opensearch` | OpenSearch | логи BFF по хешу номера (sha256/16) | — |
| `secretary` | `secretary_loki` | Grafana Explore | логи Секретаря по номеру в фильтре | — |
| `myconnect` | `profile_not_found_myconnect` | OpenSearch | `profile not found` по `msisdn` + фраза | — |
| `myconnect_call` | `attached_call_myconnect` | OpenSearch | `master:<msisdn>` + участник SIP | — |
| `noise` | `noise_loki` | Grafana Explore | логи Шумоподавления по 10-значному номеру | — |
| `recording_mgw` | `recording_mgw` | Grafana Explore | `mgw.service` по UUID | да |
| `recording_vss_crs` | `recording_vss_crs` | Grafana Explore | `vss.service` по UUID | да |
| `recording_crs` | `recording_crs` | Grafana Explore | `crs.service` по UUID | да |
| `recording_collector` | `recording_collector` | Grafana Explore | контейнер collector по UUID | да |

Ключ `calls` в реестре не участвует: он нужен только ссылке «Calls hash» в
пакетной обработке (индекс calls из `[opensearch.index_patterns]`,
поиск по хешам обоих номеров).

Профили продуктов: `recording` → zapis, sip_stack, bff; `secretary` →
secretary; `calls` → myconnect, myconnect_call; `noise` → noise; `assistant` →
пусто. Встроенные профили описаны в `core/products.py` и работают для
статического веба; каталог продуктов редактируется в
`diagnostic_sources.json` (схема v2, см. раздел 5). Первый пользовательский
блок для встроенного продукта переводит его на динамическую конфигурацию
(каталог сервисов в `core/runner.py` читает те же блоки, а статические
модули остаются фолбэком для сервисов, которых нет в динамической
конфигурации). `config.toml` при этом сохраняется как статический фолбэк.

## 9. Время и периоды поиска

```mermaid
flowchart LR
    ctx["ctx из заявки"] --> w1{"Что распознано"}
    w1 -->|"диапазон «с … до …»"| range["UTC-окна диапазона"]
    w1 -->|"одно/несколько времён"| times["UTC-окно ± window минут<br/>для каждого времени — отдельная ссылка"]
    w1 -->|"только дата"| day["08:00–20:00 местного времени"]
    w1 -->|"ничего"| none["ссылка без замены времени<br/>или период блока/модуля по умолчанию"]
    range --> graf["Grafana: from/to в UTC"]
    times --> graf
    day --> graf
    none --> osd["OpenSearch: время в Europe/Moscow,<br/>− minutes_before / + minutes_after"]
    times --> osd
    range --> osd
    day --> osd
```

Отдельное предупреждение срабатывает, когда событие старше 5 суток: Loki хранит
логи только 5 дней.

## 10. Хранилища и локальные данные

Всё хранится на машине специалиста; перечисленные пути игнорируются Git.

```mermaid
flowchart TB
    subgraph files["Файловая структура"]
        configtoml["config.toml<br/>URL сервисов, периоды, index patterns<br/>(legacy-секции grafana/opensearch)"]
        dsjson["diagnostic_sources.json, схема v2<br/>каталог продуктов + блоки,<br/>0600, атомарная запись"]
        backupsdir["backups/*.json<br/>резервные копии настроек<br/>(последние 20, 0600)"]
    end

    webapp2["webapp.py"] --> dsjson
    webapp2 --> backupsdir
    runner2["core/runner.py"] -.->|"читает блоки"| dsjson
    modules2["modules/*"] --> configtoml
    dynamic2["dynamic_sources.py"] --> dsjson
    dynamic2 --> backupsdir
```

Обработанные выгрузки потерянных звонков (`*.cleaned.xlsx`) отдаются
браузеру напрямую из памяти и на диске не появляются.

### История и откат

`core/incident_store.py` читает SQLite прежних версий в режиме `mode=ro`.
У feature и UX общие таблицы `diagnostic_cases` и `diagnostic_runs`.
UX дополнительно записывает контекст в JSON. Preview хранит исходный текст
и разобранные звонки в `case_call_imports`. Приложение читает сведения о
вложениях и импортах по принадлежности кейсу. Самостоятельные проверки
старого формата доступны по INC.

Первая запись выполняет переход к `user_version=1` вместе с сохранением
в одной транзакции `BEGIN IMMEDIATE`. Таблица `case_save_requests` обеспечивает
однократную запись при повторе запроса. Для дополнительных кейсов с одним INC
служит `case_additional_inc`, поскольку старое поле `external_inc` уникально.
Переход сохраняет старые строки, идентификаторы, окна проверок и исходные
выгрузки. При обрыве SQLite откатывает незавершённую транзакцию.

Рабочее место использует источник контекста из сохранённой диагностики.
Абсолютные интервалы хранятся вместе с продуктом, клиентом и окном поиска.
`case_call_imports` сохраняет разобранные звонки и отпечаток выгрузки для
поиска дублей. Текст новых выгрузок не сохраняется. Старые оригиналы Preview
остаются доступны в своём кейсе. Проверки и вложения продолжают использовать
таблицы `incident_checks` и `incident_attachments`. Проверки, связанные с
импортом, ограничивают удаление импорта, чтобы сохранить ссылки на материалы.

Логи используют существующие тела в `incident_attachments`. Дополнительная
таблица `case_log_details` хранит источник, заметку, имя, формат и пару
«импорт, позиция звонка». Тело и метаданные сохраняются одной транзакцией
на лог. Просмотр и изменение проверяют принадлежность кейсу. Логи из старых
проверок доступны в списке. Текст загружается при раскрытии, форматирование
и поиск выполняются в браузере.

GET `/incidents/{case_id}/logs/{log_id}/sanitized` возвращает только текст
выбранного лога. В `core/case_privacy.py` чтение идёт в одной транзакции SQLite
с повторной проверкой `data_version` после обработки. Снимок включает версии
диагностики, разобранные звонки, проверки, заметки и все логи. Изображения,
имена файлов, отдельные поля ссылок и исходные выгрузки звонков исключены.
Лимит текстовых полей суммарно 16 МиБ, до двух параллельных проверок по 30 с.

`core/privacy_worker.py` запускается с `-I -B` и получает данные через stdin.
Нужен абсолютный путь `L2TOOL_SLP_ROOT` к доверенному репозиторию Safe Log
Pipeline с модулями `src.redactor`, `src.input_loader` и `src.leak_scanner`.
Интеграционные тесты используют ту же переменную. Каждый запрос создаёт
новый RedactionContext в памяти. После обработки всех полей выполняются
`require_leak_free` с этим контекстом и `require_report_leak_free`.
Адаптер не запускает сборку архива, публикацию или запись словаря.
При сбое сервер возвращает 503 без деталей. Браузер принимает только
ответ 200 text/plain с `X-L2Tool-Privacy: verified`. Кэширование отключено.

Экспорт всей истории использует тот же обход полей кейса и тот же контекст
псевдонимов. Worker формирует Markdown из обработанных полей, затем обе
проверки оценивают итоговый текст в точности в том виде, в каком он будет
передан. Пользовательские строки помещаются в блоки кода. MD и TXT содержат
один и тот же текст в UTF-8. Изображения учитываются по количеству.

Предпросмотр возвращает размер, число логов и исключённых изображений, а также
непрозрачную ревизию. Копирование и скачивание повторяют проверку и сверяют
ревизию с выбранным предпросмотром. При изменении сохранённых данных требуется
новый предпросмотр. Ответы идут с `Cache-Control: no-store`. Снимок,
псевдонимы и готовый текст не записываются в журнал истории.

### RTP-отчёт звонка

Сервер проверяет принадлежность звонка кейсу и использует сохранённый тип
из импортированной детализации. Для допуска нужен одиночный звонок без
переадресации с точным типом «Цифровой звонок». История звонков и обработчики
анализа используют одно условие допуска.

Анализатор запускается локально в отдельном процессе из доверенной копии,
указанной в `L2TOOL_RTP_ROOT`. JSON передаётся через stdin. Перед сохранением
проверяется, что выбранный звонок остался тем же. В таблице `case_rtp_reports`
хранится последний отчёт для сочетания кейса, импорта и позиции звонка.
Исходный JSON не записывается. Экспорт истории включает отчёт через общий
контекст Safe Log Pipeline и проверяет итоговый текст.

Перед переходом создайте согласованную копию через SQLite backup. Для репетиции
используйте отдельные каталоги с синтетическими базами. Следующий пример
запускается из родительского каталога тестовых экземпляров. Он создаёт новый
файл в отдельном каталоге с правами владельца.

```python
from contextlib import closing
from pathlib import Path
import sqlite3

def backup(source, target):
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    target.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(target)) as dst:
            src.backup(dst)
            assert dst.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert not dst.execute("PRAGMA foreign_key_check").fetchall()

db = Path(".l2tool-history/incidents.sqlite3")
backup("old" / db, Path("backup/before.sqlite3"))
backup(Path("backup/before.sqlite3"), "trial" / db)
```

Запустите новую версию из `trial`, откройте старую ссылку
`/incidents?inc=…`, проверьте историю, сохраните новую диагностику и повторите
открытие. Для отката вызовите в том же примере
`backup(Path("backup/before.sqlite3"), "rollback" / db)` и запустите прежнюю
версию из каталога `rollback` на свободном локальном порту. Сверьте исходные
проверки, вложения и импорты. Копия отражает состояние на момент резервирования.
Сохраните базу из `trial` отдельно для доступа к более поздним изменениям.

## 11. Маршруты веб-приложения

Экспериментальные функции прячутся за тоглами секции `[features]` в
config.toml (`core.config.feature_enabled`): выключены по умолчанию, при
выключении их маршруты отвечают 404, а интерфейс не показывается. Сейчас
такой тогл один — `runbook` (ранбук «куда смотреть»); хранилище
`runbook.json` и его перенос в бандле работают независимо от тогла.

| Метод и путь | Назначение |
| --- | --- |
| `GET /` | главная: форма заявки, результаты, пакетная загрузка |
| `GET /?case=…` | открыть сохранённую диагностику |
| `GET /incidents` | поиск и переход по прежним ссылкам с параметром inc |
| `POST /incidents/save` | явное первое сохранение показанного результата |
| `POST /analyze` | первичная диагностика заявки |
| `POST /secondary` | второй этап по UUID звонка |
| `POST /call-history` | ссылки по каждому звонку из истории баланса |
| `POST /batch` | обработка таблицы потерянных звонков, скачивание XLSX |
| `GET /settings` | редактор источников: блоки, продукты, копии |
| `POST /settings/source` | создание / сохранение блока |
| `POST /settings/source/delete` | удаление блока |
| `POST /settings/source/toggle` | включить / выключить блок |
| `POST /settings/source/move` | сдвиг блока выше / ниже |
| `POST /settings/source/duplicate` | дублирование блока |
| `POST /settings/source/preview` | предпросмотр ссылки без сохранения |
| `POST /settings/product` | создание / переименование продукта |
| `POST /settings/product/delete` | удаление продукта (не занятого блоками) |
| `POST /settings/product/toggle-all` | включить / выключить все блоки продукта |
| `POST /settings/call-history` | номера Секретаря для истории звонков |
| `GET /settings/export-all` | бандл всех конфигов одним файлом |
| `POST /settings/import-all` | загрузка бандла всех конфигов |
| `GET /settings/export-config` | скачивание config.toml |
| `POST /settings/import-config` | замена config.toml с бэкапом |
| `POST /settings/runbook` | сохранение кейса ранбука (фича-тогл) |
| `POST /settings/runbook/delete` | удаление кейса ранбука (фича-тогл) |
| `POST /settings/runbook/import` | импорт ранбука из JSON (фича-тогл) |
| `GET /settings/runbook/export` | скачивание ранбука (фича-тогл) |
| `POST /settings/import` | импорт конфигурации из JSON |
| `POST /settings/import-toml` | перенос сервисов из config.toml в блоки |
| `POST /settings/backup/restore` | откат настроек из резервной копии |
| `GET /settings/export` | скачивание текущей конфигурации |
| `GET /reference` | справочник кодов: таблица |
| `POST /reference/import` | импорт справочника из JSON |
| `GET /reference/export` | скачивание справочника |
| `POST /runbook` | шаги кейса со ссылками по данным заявки (фича-тогл) |
| `GET /healthz` | проверка живости |
| `GET /static/*` | styles.css, app.js |

Запуск: `.venv/bin/python webapp.py` (порт 8765, браузер открывается
автоматически; флаги `--port`, `--no-browser`).

## 12. Модель безопасности

```mermaid
flowchart TB
    subgraph guard["Защита на уровне приложения"]
        host["TrustedHostMiddleware<br/>только 127.0.0.1 и localhost"]
        csrf["CSRF-токен<br/>сравнение constant-time"]
        limits["Лимиты: заявка 200 000 символов,<br/>таблица 25 МБ, конфигурация 2 МБ"]
        csp["CSP: default-src 'self'<br/>script-src 'self' · без CDN и инлайна"]
        headers["no-store · X-Frame-Options: DENY<br/>Referrer-Policy: no-referrer<br/>nosniff · Permissions-Policy"]
        tmp["Временные файлы 0600,<br/>удаление после скачивания"]
    end

    subgraph data["Защита данных"]
        local["Ничего не отправляется во внешние сервисы:<br/>ссылки открывает браузер пользователя"]
        secrets["Секреты блокируются: ключи TOML и параметры ссылок<br/>(core/url_guard.py), URL только http(s) без паролей"]
        perms["diagnostic_sources.json<br/>пишутся с правами 0600"]
    end

    host --> webapp3["webapp.py"]
    csrf --> webapp3
    limits --> webapp3
    csp --> webapp3
    headers --> webapp3
    tmp --> webapp3
    webapp3 --> data
```

## 13. Тесты, CI и ветки

- `tests/` — pytest по всем слоям: парсер, сводка кейса, ссылки сервисов,
  динамические источники, веб-маршруты (`TestClient` + `httpx`), таблицы.
- CI (`.github/workflows/ci.yml`): Python 3.10–3.12 → `ruff check .` → `pytest -q`.
- Локально: `python -m pip install -r requirements-dev.txt`,
  затем `python -m pytest -q` и `python -m ruff check .`.
- Ветки (`CONTRIBUTING.md`): `feature/*` и `temp/*` → PR в `dev`;
  перед выпуском `dev` вливается в `stage` (полная проверка), из `stage` —
  merge в `main` с тегом `vX.Y.Z`. Релизный workflow
  (`.github/workflows/release.yml`) на тег прогоняет тесты и публикует
  GitHub Release с исходниками.
- Выполненные крупные задачи и их ветки — в архиве `docs/tasks/done/`.

```mermaid
flowchart LR
    f["feature/имя"] -->|"PR"| d["dev"]
    t["temp/имя"] -->|"PR или удаление"| d
    d -->|"merge перед выпуском"| s["stage"]
    s -->|"merge + тег vX.Y.Z"| m["main"]
    m -->|"тег"| rel["GitHub Release<br/>(release.yml: тесты + публикация)"]
```

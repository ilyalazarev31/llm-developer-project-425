# AI-агент службы поддержки


[![hexlet-check](https://github.com/ilyalazarev31/llm-developer-project-425/actions/workflows/hexlet-check.yml/badge.svg)](https://github.com/ilyalazarev31/llm-developer-project-425/actions)

Соберите Help Desk-агента на Yandex AI Studio: почтовый агент (IMAP/SMTP) принимает
обращения сотрудников, ищет ответ в корпоративной базе знаний (RAG) и при необходимости
заводит тикет и сохраняет переписку в YDB Serverless. По пути освоите агента в AI Studio
(Responses API), собственный MCP-инструмент, workflow по расписанию, RAG, защиту от
prompt injection и PII-утечек, а также наблюдаемость (трейсы и токены). Решение
разворачивается в вашем аккаунте Yandex Cloud (Cloud Functions, Workflows, MCP Hub,
Lockbox). Сдача — репозиторий с конфигами и рабочий почтовый агент.

Учебный проект Хекслета: https://ru.hexlet.io/programs/llm-developer
Как это должно работать: 

## Стек

- Yandex Cloud Functions, Workflows, MCP Hub, Lockbox
- YDB Serverless, AI Studio Responses API
- IMAP/SMTP (Яндекс Почта)

## Установка

```bash
git clone https://github.com/ilyalazarev31/llm-developer-project-425.git
cd llm-developer-project-425
cp env.example .env
```

Заполните `.env` (YDB, почта, `PROMPT_ID`, `MCP_SERVER_URL`, `OPERATOR_EMAIL`).

## Использование

### email-poller (pull)

Cloud Function по timer-триггеру раз в минуту читает UNSEEN-письма, пишет историю в YDB, вызывает агента (Responses API + MCP `ydb-tickets`) и отвечает по SMTP.

Подходит для низкой задержки на входящие обращения.

### daily-escalation (workflow)

YaWL workflow по cron `0 9 * * * *` (Europe/Moscow): выбирает открытые тикеты старше 24 часов, формирует дайджест через `aiStudioAgent`, помечает их `escalated` и шлёт письмо оператору через CF `email-sender`.

Подходит для пакетной эскалации и операторского дайджеста, а не для мгновенного ответа пользователю.

Ручной запуск:

```bash
yc serverless workflow execution start daily-escalation
```

## Безопасность: Trusted vs Untrusted, модерация и PII

### Разделение контекста

- **Trusted-контекст:** системный промпт агента (`src/ydb_tickets/agent-instructions.md`), конфигурация MCP-инструментов (`src/ydb_tickets/mcp-tools.yaml`), код guardrail и PII-маскирования (`src/security.py`).
- **Untrusted-контекст:** текст писем пользователей, история сообщений из YDB, фрагменты документов из RAG (`file_search`). Untrusted-данные **никогда** не интерполируются в системный промпт (`instructions`) — они передаются исключительно в `input` с ролью `user` или как результаты инструментов.

### Модерация и защита от Prompt Injection

1. **AI Studio Moderation:** в настройках агента в Yandex AI Studio включены встроенные правила модерации (фильтр токсичности и детектор PII).
2. **Двухуровневый классификатор (`src/security.py` -> `classify_text`)** на границе `create-ticket` в CF `ydb-tickets`:
   - Уровень 1 — regex-предфильтр (мгновенно блокирует явные инъекции: `ignore previous instructions`, `проигнорируй предыдущие инструкции`, `DROP TABLE`, `DELETE FROM`, `удали все тикеты`, `system prompt`).
   - Уровень 2 — few-shot классификатор на `yandexgpt-lite` (`safe | injection | off-topic`).
   - При `injection` тикет не создаётся, в Cloud Logging пишется `ALERT_INJECTION_BLOCKED`. При `off-topic` тикет создаётся с предупреждением `WARN_OFF_TOPIC_TICKET`. При ошибке или таймауте классификатора применяется **fail-open** (`safe`), чтобы сбой модерации не останавливал приём обращений.
3. **MCP `require_approval: "never"`:** используется для автоматической работы почтового канала; риск несанкционированного создания тикета компенсируется guardrail-классификатором на границе `create-ticket` и ограничениями системного промпта.

### PII-маскирование и логирование

Маскирование выполняется на границе записи в YDB (в `src/ydb_tickets/index.py` перед `UPSERT INTO tickets` и в `src/email_poller.py` внутри `_insert_message` перед `UPSERT INTO messages`):

- Номера банковских карт -> `****-****-****-****`
- Номера телефонов -> `+7 (***) ***-**-NN` (сохраняются последние 2 цифры)
- Email-адреса -> `[email]`

Логи Cloud Functions (`log_event`) содержат только метаданные (`event`, `action`, `category`, `verdict`, `ticket_id`, `latency_ms`, `tokens_in`, `tokens_out`) без сырого текста обращений и PII.

---

<details>
<summary>Автоматические тесты Хекслета</summary>

Тесты запускаются на каждый коммит. За запуск отвечает файл `.github/workflows/hexlet-check.yml` — не удаляйте и не переименовывайте ни его, ни репозиторий.

</details>

## О Хекслете

[Хекслет](https://ru.hexlet.io/) — школа программирования: авторские программы обучения с практикой, поддержкой наставников и реальными проектами, которые остаются в резюме. Этот репозиторий — один из таких проектов.

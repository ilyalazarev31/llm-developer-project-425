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

---

<details>
<summary>Автоматические тесты Хекслета</summary>

Тесты запускаются на каждый коммит. За запуск отвечает файл `.github/workflows/hexlet-check.yml` — не удаляйте и не переименовывайте ни его, ни репозиторий.

</details>

## О Хекслете

[Хекслет](https://ru.hexlet.io/) — школа программирования: авторские программы обучения с практикой, поддержкой наставников и реальными проектами, которые остаются в резюме. Этот репозиторий — один из таких проектов.

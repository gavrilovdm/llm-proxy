# Plan: Проекты за прокси могут пользоваться подпиской ChatGPT

Spec: [spec.md](spec.md)

## Files

Новый код OpenAI лежит отдельно от пути к Claude:

- `src/openai/session-file.ts` — файл `openai.json`: идентификатор машины, `client_id`, аккаунт, токены; стирание токенов без потери идентификаторов
- `src/openai/id-token.ts` — проверка ID-токена по открытым ключам OpenAI
- `src/openai/login.ts` — вход и выход с отзывом сессии
- `src/openai/token-provider.ts` — действующий токен: чтение файла на каждый запрос, одно обновление на всех
- `src/openai/models.ts` — правило «модель относится к OpenAI», псевдонимы, список моделей
- `src/openai/tools.ts` — функции в служебный namespace и обратно, `tool_choice`
- `src/openai/chat-request.ts` — Chat Completions → Responses, отбрасывание параметров
- `src/openai/chat-response.ts` — события Responses → Chat Completions, стрим и готовый ответ
- `src/openai/responses-request.ts` — подготовка родного запроса `/v1/responses` и отказы 400
- `src/openai/events.ts` — разбор потока событий и итог вызова: расход, ошибка, завершение
- `src/openai/forward.ts` — отправка запроса, ранние и поздние ошибки, отмена при уходе клиента

Меняется существующее:

- `src/proxy/server.ts` — выбор подписки по модели, маршрут `/v1/responses`, общий список моделей
- `src/proxy/call-record.ts` — новый файл: журнал, строка `usage` и спан одного вызова, вынесены из `server.ts` для обеих подписок
- `src/proxy/telemetry.ts` — имя провайдера приходит параметром
- `src/auth/loopback.ts` — путь и имя хоста настраиваются, вызывающий получает и остальные параметры ответа
- `src/startup.ts` — новый файл: какие сессии есть и можно ли запускаться
- `src/status.ts` — новый файл: отчёт `status`, вынесен из `cli.ts`
- `src/cli.ts` — `openai login`, `openai logout`, запуск с одной подпиской
- `src/ports.ts` — типы второй подписки
- `src/dashboard/page.ts` — ссылка «Manage usage»
- `scripts/up.sh` — импорт сессии Claude Code, только если нет ни одной сессии
- `README.md`, `AGENT_SETUP.md`, `AGENTS.md` — вход, модели, подключение, ограничения, структура
- `package.json`, `package-lock.json` — версия 0.6.0

Тесты:

- `tests/support/openai.ts` — заглушка OpenAI: ключи, токены, поток событий
- `tests/openai-login.test.ts`, `tests/openai-session.test.ts`, `tests/openai-chat.test.ts`, `tests/openai-responses.test.ts`, `tests/openai-proxy.test.ts`, `tests/status.test.ts`, `tests/docs.test.ts`
- `tests/dashboard.test.ts` — новый тест ссылки

Артефакты:

- `docs/changes/2026-12-22-openai-subscription/plan.md` — этот план

## Order of work

Каждый шаг начинается с тестов, которые сначала падают, и заканчивается зелёными `npm test` и `npm run typecheck`.

1. Вход, хранение, обновление и выход: R1–R8 на заглушке. Команды `openai login` и `openai logout` уже работают.
2. Владелец один раз выполняет `openai login`. Прокси на порту 8787 при этом не трогаем.
3. Живая проверка неизвестных из spec короткими запросами: список моделей, функция в namespace, принудительный `tool_choice`, `json_schema`, веб-поиск. Формы ответов становятся данными заглушки. Если принудительный `tool_choice` не работает, останавливаюсь и иду к владельцу.
4. Чат: запрос, ответ, стриминг, инструменты, JSON, веб-поиск.
5. `/v1/responses`.
6. Маршрутизация в сервере, ошибки, отмена, список моделей, учёт расхода.
7. Запуск с одной подпиской, `status`, `up.sh`, дашборд.
8. Документация и версия.
9. Живая проверка всего списка из spec на отдельном порту, проверка субагентом `verifier`, PR.
10. После мержа: обновить службу на Маке командой `update` и проверить, что запрос к Claude и запрос к `cpxsol` отвечают. Перезапуск ненадолго прервёт все проекты, поэтому момент выбирает владелец.

## Tests that prove it

- `tests/openai-login.test.ts` → R1, R2, R3, R7
- `tests/openai-session.test.ts` → R4, R5, R6, R8
- `tests/status.test.ts` → R9
- `tests/openai-proxy.test.ts` → R10, R11, R12, R20, R21, R22, R23, R24
- `tests/openai-chat.test.ts` → R13, R14, R15, R16, R17
- `tests/openai-responses.test.ts` → R18, R19
- `tests/dashboard.test.ts` → R25
- `tests/docs.test.ts` → R26
- `tests/consumer-contracts.test.ts`, `tests/proxy.test.ts`, `tests/telemetry.test.ts` без правок → путь к Claude прежний
- живая проверка из spec → то, что заглушка доказать не может

## Riskiest step

Шаг 6. Сейчас сервер сначала берёт токен Claude, а потом читает тело запроса. Чтобы выбрать подписку по модели, порядок меняется, и ошибка здесь сломает все пять проектов. Заметим по контрактным тестам: они должны пройти без единой правки. Учёт расхода выносится в отдельный файл до добавления OpenAI, отдельным коммитом с зелёными тестами.

Второй риск — шаг 3: документация не описывает принудительный вызов функции в namespace. Поэтому он стоит до кода инструментов.

## Rejected options

- Внутренний адрес Codex `chatgpt.com/backend-api` — документация OpenAI прямо просит его не использовать
- Импорт `~/.codex/auth.json` — это сессия другого приложения, и общий refresh-токен разлогинивал бы одну из сторон
- Пакет `openai` как зависимость — нужны только один POST и разбор событий, которые прокси и так умеет делать
- Библиотека для JWT — алгоритм один, RS256, его проверяет `node:crypto`
- Общий интерфейс провайдера для Claude и OpenAI — форматы запросов, ошибок и событий разные, общими остаются только учёт расхода и проверка ключа
- Расширить `RefreshingTokenProvider` — он держит сессию в памяти и делит её с Keychain, а здесь файл должен читаться на каждый запрос

## Departures

- `src/openai/endpoints.ts`, `src/openai/oauth.ts` — адреса OpenAI и запрос токенов вынесены отдельно: ими пользуются и вход, и обновление, и выход
- `src/openai/failure.ts` — единый вид ошибки OpenAI: статус, код, текст; нужен чату, `/v1/responses` и потоку
- `src/openai/stream.ts` — отправка запроса и ожидание первого содержательного события, вынесены из `forward.ts`
- `src/openai/native-response.ts` — обратный перевод `/v1/responses`: имена функций, сборка готового объекта
- `tests/support/openai-proxy.ts` — запуск прокси с заглушкой для трёх тестовых файлов
- `src/ports.ts` не изменился: вторая подписка использует существующий `TokenProvider`
- Принудительный `tool_choice` по имени в namespace OpenAI не находит (живая проверка). Поведение для клиента сохранено без похода к владельцу: прокси отправляет только названную функцию и `tool_choice: required`, вживую работает на `gpt-6-luna`, `gpt-6.2-sol` и `gpt-6.3-astra`

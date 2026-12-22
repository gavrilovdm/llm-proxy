# llm-proxy

Родитель: [hub/projects/non-work/agents-ai](https://github.com/gavrilovdm/hub/blob/main/domains/projects/non-work/agents-ai/AGENTS.md)

Связи: через него ходят в LLM [ai-agent-layer](https://github.com/gavrilovdm/ai-agent-layer), [vacancy-parser](https://github.com/gavrilovdm/vacancy-parser), [job-agent](https://github.com/gavrilovdm/job-agent), [gavrisalive](https://github.com/gavrilovdm/gavrisalive) и [landing-factory](https://github.com/gavrilovdm/landing-factory) (`127.0.0.1:8787`); что каждый из них ждёт от прокси — `tests/consumer-contracts.test.ts`

## Что это

OpenAI-совместимый прокси к двум подпискам: принимает запросы в формате OpenAI, проверяет ключ `cpx_...` и по имени модели выбирает подписку. `gpt-*` и `cpxastra`/`cpxsol`/`cpxluna` уходят в Responses API OpenAI с сессией ChatGPT, остальные — в Messages API Anthropic с OAuth-токеном сессии Claude Code. Работает для Cursor и любого OpenAI-клиента.

## Команды

```bash
npm install
npm run build       # tsc → dist/
npm test            # vitest
npm run typecheck
node dist/cli.js start   # прокси на 127.0.0.1:8787, healthz: /healthz
node dist/cli.js report --out ~/reports/llm-$(date +%F).md   # недельный отчёт; --no-llm — только цифры, --proxy <url> — другой прокси
npm start                # scripts/up.sh: недостающие шаги (install, build, импорт сессии, ключ) и запуск на переднем плане
```

## Структура

- `src/cli.ts` — CLI: `import-claude-code`, `openai login`, `openai logout`, `key`, `start`, `status`, `install-service`, `update`
- `src/startup.ts`, `src/status.ts` — какие подписки готовы (для запуска нужна хотя бы одна) и отчёт `status`
- `src/openai/` — подписка ChatGPT: вход и сессия (`login.ts`, `token-provider.ts`, `~/.llm-proxy/openai.json`), перевод чата в Responses и обратно (`chat-request.ts`, `chat-response.ts`), родной `/v1/responses` (`responses-request.ts`, `native-response.ts`), отправка и ошибки (`forward.ts`, `stream.ts`, `failure.ts`)
- `src/proxy/` — HTTP-сервер и маршрутизация; `call-record.ts` — журнал, строка `usage` и спан одного вызова для обеих подписок; `telemetry.ts` — спан и метрики OpenTelemetry на каждый чат-запрос (только API, без SDK — no-op)
- `src/dashboard/` — дашборд `/dashboard`: `usage-file.ts` (журнал вызовов `~/.llm-proxy/usage.jsonl`), `aggregate.ts` (сводка для страницы), `routes.ts` (страница без ключа, API с ключом), `page.ts` (сама страница, без внешних запросов)
- `src/telemetry-sdk.ts` — включает экспорт OTLP в `start`, если задан `OTEL_EXPORTER_OTLP_ENDPOINT` (или в `~/.llm-proxy/otel.env`)
- `src/adapters.ts` — конвертация OpenAI ↔ Anthropic; картинки (`image_url`) из user-сообщений уходят в Anthropic блоком `image` (`proxy/openai-adapter.ts`)
- `src/auth/`, `src/keys.ts` — OAuth-сессия и ключи `cpx_`; redirect URI логина — `http://localhost:<порт>/callback` (Anthropic не принимает `127.0.0.1`), слушаем при этом только `127.0.0.1`
- `src/home.ts` — каталог состояния `~/.llm-proxy`; переносит `~/.cursor-proxy` (старое имя проекта) и читает `CURSOR_PROXY_*` как запасные `LLM_PROXY_*`
- `src/service/` — launchd (`com.llm-proxy`; старый `com.cursor-proxy` снимается при `install-service`) / systemd
- `src/report/` — команда `report`: тянет наблюдения из Langfuse (`/api/public/v2/observations`, без полей `io`; из метаданных остаются только нужные атрибуты), считает по `cpx.project` × модель вызовы, ошибки, токены, p50/p95 против прошлого периода, и отдаёт агрегаты (без трейсов) в LLM на короткий разбор. Ключи — `~/.llm-proxy/report.env`: `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `CPX_API_KEY`
- `AGENT_SETUP.md` — пошаговая установка для агента (Mac, сервер, подключение проекта)
- `tests/consumer-contracts.test.ts` — контракты потребителей: по `describe` на репозиторий из «Связей», запросы и читаемые поля ответа взяты из их кода; апстрим — заглушка

## Соглашения и подводные камни

- Никогда не печатай, не логируй и не коммить ключ `cpx_...` и содержимое `~/.llm-proxy/`.
- Порт 8787 наружу не открывать: публичный доступ только через ngrok или reverse proxy с TLS.
- Текст промптов и ответов в спаны — только при `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true`: через прокси идут промпты всех проектов, в том числе с личными данными.
- Подписка ChatGPT принимает не всё (проверено вживую 2026-12-22): функции — внутри namespace, а принудительный `tool_choice` по имени там не находит функцию, поэтому прокси оставляет одну функцию и шлёт `required`; `temperature`, `max_output_tokens`, `service_tier` отбрасываются; `json_object` требует слово JSON в сообщениях; `output` в `response.completed` бывает пустым, ответ собирается из событий.
- Refresh-токен OpenAI одноразовый: `openai.json` не копировать между машинами, у каждой свой `openai login`.
- Строка `usage project=… model=… in=… out=…` в логе и атрибуты спанов — формат для потребителей (дашборд, разбор логов); менять осознанно.
- Один прокси на машину. Упавший тест в `consumer-contracts.test.ts` называет потребителя, которого ломает изменение: ломающее изменение — только вместе с задачей в его репозитории. Новый потребитель — новый `describe` там же и строка в «Связях».
- Комментарии и git: код без поясняющих комментариев и JSDoc, разрешены только `WORKAROUND:` и `SECURITY:` (`hub/engineering/design.md`). `.claude/kit.json` подключает общие хуки hub: мерж и история основной ветки защищены `merge_gate`. Модуль `changes`: изменение больше мелкой правки идёт цепочкой `intent.md` → `spec.md` → `plan.md` в `docs/changes/<дата>-<slug>/` (`hub/engineering/changes.md`), CI сверяет diff с планом, ID требований с тестами и запрещает поясняющие комментарии в новых строках.
- Роли (`.github/workflows/roles.yml`, модули `roles` и `review` из hub) — те же файлы, что в hub, своих правок в них нет. Репозиторий публичный, поэтому при запуске полный вывод модели выключается и в артефакт уходят только цифры, PR из форков и обсуждения с чужими комментариями роли не берут (проверка `role_check.py trusted` стоит прямо перед каждым запуском модели), вердикт принимается только от App ревьюера. Эту защиту держит `tests/roles-public.test.ts`, его и остальные тесты в CI запускает `tests.yml`. Обновление приходит PR `kit/update` из hub (`scripts/kit.py update`), имена workflow этого репозитория — `settings` в `.claude/kit.json`. Правила ревью — `REVIEW.md`.
- Issues и pull requests (заголовок, описание, комментарии) — на английском.
- Вышла новая модель → проверить на ней через прокси `temperature`, `tool_choice` и `response_format`: правила в `src/proxy/openai-adapter.ts` заданы по именам моделей, и без новой строки модель отвечает 400. Затем обновить таблицы в README, раздел Models. Псевдонимы `cpx*` переводить на новую модель только с согласия владельца: их используют все потребители.

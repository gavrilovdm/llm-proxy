# Spec: Проекты за прокси могут пользоваться подпиской ChatGPT

Intent: [intent.md](intent.md)
Status: accepted

Документация OpenAI, на которую опирается spec:

- [вход](https://developers.openai.com/siwc/token-sharing-open-source/sign-in) и [сессии](https://developers.openai.com/siwc/token-sharing-open-source/profiles-and-sessions)
- [запросы к моделям](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference)
- [ограничения preview](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)
- [ошибки](https://developers.openai.com/siwc/token-sharing-open-source/errors-and-recovery)

## Requirements

### Вход и сессия

1. R1: `llm-proxy openai login` открывает браузер на странице входа OpenAI и принимает ответ на `http://127.0.0.1:<порт>/auth/callback`. Первый вход идёт с `client_id=dynamic_agent_client`, следующие с выданным при первом входе `client_id`. Идентификатор машины `ext_agent_host_id` создаётся один раз и не меняется.
2. R2: сессия сохраняется, только если подпись ID-токена, издатель, получатель, срок и `nonce` верны, а при повторном входе совпадает и аккаунт. Иначе команда завершается ошибкой, а прежняя сессия остаётся на месте.
3. R3: если пользователь не дал разрешение `chatgpt.tokens.use.direct`, вход завершается ошибкой, которая называет это разрешение.
4. R4: сессия хранится в `~/.llm-proxy/openai.json` с правами `0600`. Токены OpenAI не попадают в логи, спаны и ответы клиентам, а ключ `cpx_` не уходит в OpenAI.
5. R5: прокси обновляет токен доступа до истечения срока. Одновременные запросы вызывают одно обновление, новый refresh-токен заменяет старый.
6. R6: если OpenAI окончательно отклонил refresh-токен, прокси стирает токены, сохраняет `client_id` и отвечает 401 с командой для входа. Временный сбой сети или ответ `5xx` токены не стирает.
7. R7: `llm-proxy openai logout` отзывает сессию у OpenAI и стирает токены. Если отозвать не удалось, токены всё равно стираются, а команда сообщает, что отзыв не подтверждён.
8. R8: вход и выход действуют на уже запущенный прокси без перезапуска.
9. R9: `llm-proxy status` показывает обе подписки: есть ли сессия и когда истекает токен. Прежние поля `status --json` сохраняются.
10. R10: прокси запускается, если есть хотя бы одна сессия. Запрос к модели без сессии получает 401 с командой входа для нужной подписки, вторая подписка при этом работает. Без обеих сессий прокси не запускается.

### Чат

11. R11: запрос к `/v1/chat/completions` с моделью `gpt-*` или её псевдонимом уходит на `https://api.openai.com/v1/responses` с `store: false` и `stream: true`. Все остальные модели уходят в Anthropic как раньше.
12. R12: ответ приходит в формате Chat Completions и со стримингом, и без него: текст, `finish_reason`, `usage`, запрошенное имя модели. Стриминг передаёт текст по мере поступления.
13. R13: история диалога передаётся целиком. Сообщения `system` и `developer` становятся инструкциями, картинки `image_url` доходят до модели.
14. R14: вызов инструментов работает в обе стороны: `tools`, все варианты `tool_choice`, `tool_calls` в ответе и результаты `role: tool` в следующем запросе. Имена инструментов у клиента не меняются.
15. R15: `response_format` с `json_schema` и `json_object` возвращает JSON в `message.content`.
16. R16: параметры, которые этот доступ не принимает, отбрасываются, запрос проходит. В лог пишутся имена отброшенных параметров без значений.
17. R17: `web_search_options` в чате включает веб-поиск OpenAI, ссылки приходят в `message.annotations`, а при стриминге в `delta.annotations`.

### `/v1/responses`

18. R18: `/v1/responses` принимает модели `gpt-*` и отдаёт ответ в родном формате: события при `stream: true` и готовый объект без стриминга. Функции и `web_search` работают, имена функций у клиента не меняются.
19. R19: `previous_response_id`, `conversation` и `background: true`, а также модель, которая не относится к OpenAI, дают на `/v1/responses` ответ 400 с объяснением и не доходят до OpenAI.

### Ошибки, модели, учёт

20. R20: исчерпанный лимит даёт 429 со ссылкой на `https://chatgpt.com/settings/usage`. Прокси не повторяет запрос и не переключает подписку. Остальные ошибки OpenAI сохраняют статус, код и текст.
21. R21: ошибка, пришедшая до первого фрагмента ответа, возвращается обычным HTTP-статусом даже при `stream: true`. Ошибка после первого фрагмента приходит событием с полем `error`, и стрим не притворяется успешным.
22. R22: если клиент разорвал соединение, прокси прекращает запрос к OpenAI.
23. R23: `/v1/models` объединяет модели обеих подписок и псевдонимы. Недоступная подписка не мешает увидеть модели второй.
24. R24: каждый вызов `gpt-*` через чат или `/v1/responses` попадает в журнал дашборда и в строку `usage project=… model=…`. Токены из кэша считаются отдельно от `in`. В спане `gen_ai.provider.name` равен `openai`.
25. R25: на дашборде есть ссылка «Manage usage» на настройки расхода ChatGPT.
26. R26: `AGENT_SETUP.md` и `README.md` описывают вход, модели, подключение проекта, общий с владельцем лимит, назначение доступа и вход на сервере.

## Acceptance criteria

- R1: `it("R1 registers once and reuses the issued client id")` (`tests/openai-login.test.ts`): параметры адреса входа при первом и втором входе.
- R2: `it("R2 rejects an ID token that fails validation")` (`tests/openai-login.test.ts`): по случаю на каждую проверку, файл сессии не изменился.
- R3: `it("R3 names the missing plan scope")` (`tests/openai-login.test.ts`): ответ без разрешения, сессии нет.
- R4: `it("R4 keeps OpenAI tokens private")` (`tests/openai-session.test.ts`): права файла; токенов нет в логах и ответе; `cpx_` нет в запросе к заглушке OpenAI.
- R5: `it("R5 refreshes once for concurrent requests")` (`tests/openai-session.test.ts`): одно обращение за токеном, новый refresh-токен на диске.
- R6: `it("R6 clears tokens only on a terminal refresh error")` (`tests/openai-session.test.ts`): `invalid_grant` против `503`.
- R7: `it("R7 revokes on logout and says when it could not")` (`tests/openai-login.test.ts`): успех и сбой сети.
- R8: `it("R8 picks up login and logout without a restart")` (`tests/openai-session.test.ts`): файл меняется между двумя запросами.
- R9: `it("R9 reports both subscriptions")` (`tests/status.test.ts`): новые поля есть, прежние на месте.
- R10: `it("R10 serves one subscription without the other")` (`tests/openai-proxy.test.ts`): по запросу к каждой подписке при одной сессии и отказ запуска без сессий.
- R11: `it("R11 routes gpt models to OpenAI and the rest to Anthropic")` (`tests/openai-proxy.test.ts`): адрес и тело запроса.
- R12: `it("R12 answers in chat completions format")` (`tests/openai-proxy.test.ts`): оба режима, первый фрагмент приходит до конца ответа.
- R13: `it("R13 sends the whole conversation with instructions and images")` (`tests/openai-chat.test.ts`): тело запроса.
- R14: `it("R14 round-trips tool calls under the client's names")` (`tests/openai-chat.test.ts`): запрос, ответ и следующий ход, каждый вариант `tool_choice`.
- R15: `it("R15 returns JSON for response_format")` (`tests/openai-chat.test.ts`): оба формата.
- R16: `it("R16 drops unsupported parameters and logs their names")` (`tests/openai-chat.test.ts`): тело запроса и строка лога.
- R17: `it("R17 maps web_search_options and returns citations")` (`tests/openai-chat.test.ts`): запрос и `annotations` в обоих режимах.
- R18: `it("R18 serves the native responses format")` (`tests/openai-responses.test.ts`): стрим, готовый объект, имя функции.
- R19: `it("R19 refuses stateful and non-gpt requests")` (`tests/openai-responses.test.ts`): 400, к OpenAI обращений нет.
- R20: `it("R20 reports the plan limit as 429 without retrying")` (`tests/openai-proxy.test.ts`): одно обращение к OpenAI, ни одного к Anthropic.
- R21: `it("R21 surfaces failures before and after the first chunk")` (`tests/openai-proxy.test.ts`): оба случая.
- R22: `it("R22 aborts upstream when the client leaves")` (`tests/openai-proxy.test.ts`): сигнал отмены на заглушке.
- R23: `it("R23 merges both model lists and survives one failing")` (`tests/openai-proxy.test.ts`): три случая.
- R24: `it("R24 records gpt calls in the journal, log and span")` (`tests/openai-proxy.test.ts`): запись, строка лога и атрибут, для чата и `/v1/responses`.
- R25: `it("R25 links to ChatGPT usage settings")` (`tests/dashboard.test.ts`): ссылка на странице.
- R26: `it("R26 documents the ChatGPT plan setup")` (`tests/docs.test.ts`): в обоих файлах есть команда входа, в `AGENT_SETUP.md` ссылка на условия OpenAI.

Кроме тестов, перед мержем кода нужна живая проверка после входа владельца: чат, стриминг, функция с принудительным `tool_choice`, JSON-схема, картинка, веб-поиск и `/v1/responses`. Результат записывается в PR.

## Tests this change rewrites

- none

`tests/consumer-contracts.test.ts`, `tests/proxy.test.ts` и `tests/telemetry.test.ts` остаются без правок и доказывают, что путь к Claude не изменился.

## Design

**Выбор подписки.** Подписку определяет только имя модели, одно правило в одном месте. У каждой подписки свой источник токена и свой адрес. Общий вход остаётся прежним: проверка ключа `cpx_`, имя проекта, журнал, спан.

**Вход.** OAuth с PKCE на адресах OpenAI из [их описания](https://auth.openai.com/.well-known/openid-configuration). Существующий приёмник ответа получает настраиваемые путь и имя хоста: OpenAI требует `127.0.0.1`, Anthropic требует `localhost`. Подпись ID-токена (RS256) проверяется средствами Node по открытым ключам OpenAI, новых зависимостей нет.

**Хранение.** Файл `openai.json` содержит идентификатор машины, выданный `client_id`, аккаунт, токены, разрешения и срок. Запись атомарная, как у `credentials.json`. Выход стирает токены и оставляет идентификаторы, поэтому следующий вход не создаёт новое приложение в настройках ChatGPT. Прокси сверяется с файлом при каждом запросе, поэтому вход и выход видны сразу.

**Чат.** Запрос переводится из Chat Completions в Responses, поток событий переводится обратно. OpenAI здесь всегда отвечает потоком, поэтому ответ без стриминга собирается из него. Успехом считается только событие `response.completed`; `response.incomplete` даёт `finish_reason` `length` или `content_filter`.

**Инструменты.** Этот доступ просит [объединять функции в namespace](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations). Прокси заворачивает функции клиента в один служебный namespace и убирает его из ответа. Namespace, который клиент прислал сам, прокси не трогает.

**`/v1/responses`.** Тело почти не меняется: прокси ставит `store` и `stream`, превращает строковый `input` в список, роль `system` в `developer`, убирает неподдерживаемые поля и заворачивает функции.

**Ошибки.** HTTP-заголовки клиенту отправляются после первого содержательного события, поэтому ранний отказ сохраняет настоящий статус. Формат ошибки: `{"error": {"message", "type", "code"}}`.

**Псевдонимы.** `cpxastra` → `gpt-6.3-astra`, `cpxsol` → `gpt-6.2-sol`, `cpxluna` → `gpt-6-luna`. Имена взяты из списка моделей Codex на этой машине; доступны ли они через новый вход, `unverified`, проверяется первым запросом списка моделей.

## Decisions by default

- Как прокси узнаёт модели OpenAI → по началу имени `gpt-`, потому что список моделей меняется, а запрос к нему на каждый вызов добавил бы задержку и точку отказа.
- Команды → `openai login` и `openai logout`, потому что `login` уже занят входом в Anthropic и менять его значение нельзя.
- Псевдонимы → по одному на линейку, потому что Cursor перехватывает знакомые ему имена, а у Claude уже есть `cpx*`.
- Неподдерживаемые параметры → отбрасываются, потому что `temperature` для Claude 5 прокси уже отбрасывает, а многие клиенты шлют его всегда.
- `previous_response_id` → ошибка, а не отбрасывание, потому что без него модель молча потеряла бы контекст.
- Запасной импорт сессии из Codex → не делаем, потому что intent требует официальный доступ.
- `npm start` → импортирует сессию Claude Code, только если нет ни одной сессии, потому что иначе прокси с одной подпиской ChatGPT не запустится этой командой.
- Вход на сервере → через SSH-туннель на порт входа, потому что у сервера тогда своя сессия и свой идентификатор, а Мак и сервер не отбирают друг у друга refresh-токен.

## Out of scope

- Автоматическое переключение между подписками.
- Отдельные ключи или лимиты на проект.
- `/v1/responses` для моделей Claude и WebSocket.
- Несколько аккаунтов ChatGPT одновременно.
- Генерация картинок, поиск по файлам, Code Interpreter, аудио и embeddings: первые четыре [этот доступ не поддерживает](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations), embeddings идут по другому адресу.
- Перевод проектов на `gpt-*`.

## Risks and flagged concerns

- **Доступ в режиме preview.** OpenAI может изменить условия или формат. Правила OpenAI собраны в отдельных модулях, путь к Claude от них не зависит. Решение не требуется.
- **Функции в namespace.** Как этот доступ отвечает на принудительный `tool_choice` для функции внутри namespace, документация не описывает: `unverified`. Проверяется вживую сразу после входа, до остального кода инструментов. Если не сработает, исполнитель вернётся с вариантами, решает владелец.
- **Нет ограничения длины ответа.** `max_output_tokens` не принимается, поэтому `max_tokens` клиента для `gpt-*` не действует и длинный ответ тратит больше лимита. Это описывается в `AGENT_SETUP.md`.
- **Общий ключ.** Ключ `cpx_` теперь открывает обе подписки. Утечка ключа вместе с публичным адресом даст расход и ChatGPT. `AGENT_SETUP.md` уже запрещает открывать порт наружу и печатать ключ. Недельный лимит приложения владелец может задать в настройках ChatGPT.
- **Проекты с посторонними пользователями.** Владелец допустил все проекты. OpenAI описывает этот доступ для open-source и локально запущенных приложений, а для платных и удалённо размещённых просит [заявку](https://openai.com/form/sign-in-with-chatgpt-interest/). Инструкция предупреждает об этом, выбор модели в каждом проекте остаётся за владельцем.
- **Второй получатель данных.** Промпты проекта, перешедшего на `gpt-*`, уходят в OpenAI. Перехода без смены модели в проекте не бывает.

## Open questions

- none

## Amendments

- none

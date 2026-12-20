# Проверка Polymarket

3 декабря 2026 года публичные Gamma, CLOB и рыночный WebSocket вернули данные CS2 без ключа, кошелька и входа в аккаунт. Проверка охватывает обнаружение матчей, оба исхода, глубину стакана и обновления во время игры. Это краткая сетевая проверка, длительность наблюдения за LIVE-потоком составила 18 секунд.

| Интерфейс | Запрос | Что удалось получить |
|---|---|---|
| Gamma | `GET https://gamma-api.polymarket.com/sports` | Для `sport=cs2` получены `primaryTagId=100780` и `series="10310"`. |
| Gamma | `GET /events?tag_id=100780&active=true&closed=false&order=id&ascending=false&limit=50` | 50 объектов на первой странице. В выборке были матчи, отдельные карты и неподдерживаемые рынки. |
| Gamma | `GET /events/keyset` с теми же фильтрами и `limit=2` | Вернулись два события и `next_cursor`. Следующая страница принимает `after_cursor`. Для страниц больше 50 Gamma требует заголовок `Accept-Encoding: gzip`. |
| CLOB | `POST https://clob.polymarket.com/books` | Получены стаканы трёх запрошенных активов двух версий протокола. Тело запроса — JSON-массив объектов с полем `token_id`. |
| CLOB | `POST /last-trades-prices` | Тот же формат запроса, ответ по каждому `token_id` содержит `price` и `side`. |
| CLOB | `GET /prices-history?market=<asset_id>&interval=1d&fidelity=5` | Для первого исхода Team Falcons — 1WIN получено 172 исторических наблюдения `t,p`. Время `t` измерено в секундах Unix, `fidelity` — в минутах. |
| CLOB | `GET /fee-rate?token_id=<asset_id>` | Ответ `{"base_fee":1000}`. Экономические параметры комиссии этого рынка Gamma возвращает отдельно в `feeSchedule`. |
| Market WebSocket | `wss://ws-subscriptions-clob.polymarket.com/ws/market` | Подписка на два токена FUT Esports — G2 дала 6 снимков `book`, 523 сообщения `price_change`, 4 `best_bid_ask` и 2 `last_trade_price`. На текстовый `PING` пришёл `PONG`. |

### Обнаружение события и рынка

Для тенниса сканер получает общий тег через `GET /tags/slug/tennis` и отдельно обходит страницы `/events/keyset`. В ответах от 20 декабря 2026 года у ATP, WTA, ITF и UTR рынок победителя матча имел тип `moneyline` без метки `groupItemTitle`. Сканер проверяет соответствие обоих исходов участникам матча. Рынки сетов, фор и тоталов исключены. Если в стакане нет заявок на продажу, цена покупки и спред для этого исхода отсутствуют.

Начало игры находится в `event.startTime` или `market.gameStartTime`. У события есть отдельная дата открытия рынка. Часть будущих матчей не содержит флага `live`. Даже при фильтре `closed=false` встречаются события с `ended=true` и уже закрытыми вложенными рынками. Идентифицировать CS2 позволяет `event.sport.sport` или тег `counter-strike-2`. В карточке команды поле `league` может сохранять историческое значение `csgo`. В `eventMetadata` этап матча может быть разнесён по `league`, `serie` и `tournament`. [Gamma и постраничная выдача](https://docs.polymarket.com/api-reference/events/list-events-keyset-pagination)

В проверенных ответах победителю матча соответствует тип `moneyline`, победителю карты — `child_moneyline` с номером в `groupItemTitle`, например `Map 1 Winner`. Исход и актив связываются по индексу в массивах. У v1 идентификаторы приходят в JSON-строке `clobTokenIds`, у v2 следует использовать массив `positionIds`. В выбранном событии v2 Gamma прислала также совместимое представление в `clobTokenIds`. [Идентификаторы рынков и исходов](https://docs.polymarket.com/market-data/market-details)

У победителя матча и победителя карты отдельные условия. В проверенных правилах выплата при отмене может составить 0,50 на каждый контракт, срок переноса менялся с 7 до 14 дней между образцами, а исход после технического поражения зависит от фактического начала игры и причины дисквалификации. Для ручной сверки нужен текст `market.description` именно выбранного рынка.

### Цены и время

У Team Falcons — 1WIN в одном снимке лучшие bid/ask составляли 0,74/0,75 и 0,25/0,26. Ответы стакана связаны с запросом по `asset_id`. Лучшие уровни определяются числовыми максимумом bid и минимумом ask среди уровней с положительным размером. В проверенной партии `/books` оба исхода содержали один и тот же `last_trade_price` 0,250. Отдельный последующий запрос сделок по токенам дал цены 0,75 и 0,26. Точки исторического ряда показывают исторические цены источника. Для восстановления доступной цены покупки на конкретный момент нужен сохранённый ask. [Стакан](https://docs.polymarket.com/api-reference/market-data/get-order-books-request-body) · [Последние сделки](https://docs.polymarket.com/api-reference/market-data/get-last-trade-prices-request-body) · [Исторические цены](https://docs.polymarket.com/api-reference/markets/get-prices-history)

Время CLOB `timestamp` приходит строкой Unix в миллисекундах. Соседние стаканы в одной REST-партии могут иметь сильно различающиеся временные метки. Серверный timestamp следует хранить отдельно от локального момента получения. Поле Gamma `updatedAt` относится к метаданным и может обновиться независимо от стакана.

В подписку отправлен объект с `type="market"`, `assets_ids` и `custom_feature_enabled=true`. Начальные снимки могут прийти в JSON-массиве. В `price_change` каждый элемент `price_changes` содержит свой `asset_id`, сторону, цену и новый размер уровня. Размер 0 удаляет уровень. При переподключении глубину нужно восстановить из полного снимка. [Спецификация Market Channel](https://docs.polymarket.com/api-reference/wss/market)

Цена одного контракта до комиссии равна лучшему ask. У выбранного рынка Gamma сообщила `feesEnabled=true`, `feeSchedule.rate=0.05`, `exponent=1`, `takerOnly=true`. Для единичного контракта комиссия в этом случае равна `rate × p × (1 − p)`. Ставку и параметры кривой следует читать у самого рынка. [Комиссии](https://docs.polymarket.com/trading/fees) · [Параметры рынка](https://docs.polymarket.com/market-data/market-details#trading-fees) · [Ограничения частоты запросов](https://docs.polymarket.com/api-reference/rate-limits)

### Регрессионные снимки

В `tests/fixtures/polymarket_gamma.json` сохранены выбранные поля реальных событий 1495719 и 1498934, по одному рынку победителя матча, карты и тотала на событие. `polymarket_books.json` и `polymarket_last_trades.json` содержат соответствующие ответы CLOB. В `polymarket_ws_delta.json` сохранено изменение из отдельного LIVE-матча FUT Esports — G2. Снимки предназначены для автономных тестов и отражают состояние рынка во время проверки.

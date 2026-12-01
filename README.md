# Ddh — Telegram Session Checker

Python 3.10+; проверка собственных Telegram `.session` файлов через CLI или бота.

## Установка и запуск

```sh
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export BOT_TOKEN='токен из BotFather'
python app.py
```

Токен задаётся через переменную окружения `BOT_TOKEN`. Файл `.env` автоматически не загружается. Если ранее опубликованный токен отозван, создайте новый через BotFather. Для своих реквизитов Telegram API задайте `API_ID` и `API_HASH` (my.telegram.org).

CLI работает без токена бота:

```sh
python app.py --file account.session
python app.py --zip sessions.zip --threads 5 --output report.xlsx
python app.py --folder ./sessions
```

## Файлы до 300 МБ в боте

Облачный Telegram Bot API позволяет скачивать файлы только до 20 МБ.
Для приёма `.session` и `.zip` до **300 × 1024 × 1024 байт** нужен
[локальный Telegram Bot API сервер](https://github.com/tdlib/telegram-bot-api).
Одного изменения лимита в Python недостаточно.

1. Установите `telegram-bot-api` по инструкции проекта. Остановите бота.
2. Перед первым переходом вызовите `logOut` на облачном API:

   ```sh
   curl --fail "https://api.telegram.org/bot${BOT_TOKEN}/logOut"
   ```

3. Запустите сервер **с `--local`** на том же хосте, что и Python-бот:

   ```sh
   telegram-bot-api --api-id="$API_ID" \
     --api-hash="$API_HASH" --local \
     --http-ip-address=127.0.0.1 --http-port=8081
   ```

4. В другом терминале запустите бота:

   ```sh
   export BOT_API_URL='http://127.0.0.1:8081'
   python app.py
   ```

`API_ID` и `API_HASH` получите на my.telegram.org. `BOT_TOKEN` должен быть
задан в окружении. Не публикуйте Bot API сервер в интернете без защиты.
В режиме `--local` файлы читаются напрямую с диска сервера: процесс бота
должен иметь доступ к тем же абсолютным путям и права чтения. Если используете
контейнеры, подключите общий каталог по **одинаковому пути** в обоих контейнерах.

Размер проверяется до загрузки и после неё, тайм-аут передачи — 30 минут.
Без `BOT_API_URL` бот продолжает работать через облачный API с лимитом 20 МБ.
Предусмотрите свободное место для исходного архива, распакованных файлов и
результатов; распакованный архив может быть намного больше 300 МБ.
Лимит количества проверяемых сессий остаётся прежним: 1000 на файл.

Количество потоков должно быть больше нуля. На каждый сетевой запрос установлен тайм-аут; обработка большого архива может занять несколько минут. Один токен должен обслуживаться одним процессом polling.

## Проверки

```sh
python -m unittest discover -s tests -v
```

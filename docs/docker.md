# Запуск HouseRadar в Docker

Нужны Docker Engine с Compose v2 на Linux или Docker Desktop в режиме Linux
containers на Windows. Все команды выполняются из корня проекта.

Для переноса на сервер используйте [пошаговую инструкцию](server.md): она включает
права на файлы Linux, проверку до запуска и экспорт/импорт текущей SQLite-базы.

Если Docker Desktop на Windows показывает `Virtual Machine Platform not enabled`,
а `wsl --status` сообщает, что WSL не установлен, откройте PowerShell **от имени
администратора** и выполните:

```powershell
wsl --install --no-distribution
```

После успешной установки перезагрузите Windows и снова откройте Docker Desktop.
Проверьте `docker version`: должны отображаться секции Client и Server.
Команда устанавливает WSL без отдельного пользовательского дистрибутива;
подробности — в [инструкции Microsoft](https://learn.microsoft.com/en-us/windows/wsl/basic-commands).

## Настройки и запуск

1. Если `.env` ещё нет, скопируйте `.env.example` в `.env`.
2. Заполните `BOT_TOKEN`, числовой `ADMIN_ID`, `PAYMENT_DETAILS` и контакты
   поддержки. Для QR положите изображение в `assets/payment-qr.png` и укажите
   `QR_IMAGE_PATH=assets/payment-qr.png`. Без QR оставьте это поле пустым.
3. Остановите прежний запуск бота в PyCharm/терминале: на один токен нужен один
   процесс polling. Убедитесь, что перенесли существующую базу, если она уже используется.
4. Соберите образ и запустите сервис:

```sh
docker compose up -d --build
docker compose logs -f --tail=100 bot
```

В образе Python 3.14, зависимости проекта и Chromium от Playwright 1.63.0.
Windows-пути и `BROWSER_CHANNEL=msedge` из локальных настроек для контейнера
не подходят: Compose принудительно задаёт встроенный Chromium и
`DB_PATH=/data/housekg.db`. QR указывайте относительным путём `assets/...`.
Для Telegram-прокси `localhost` внутри контейнера означает сам контейнер.
Если прокси работает на Windows-хосте Docker Desktop, вместо него укажите
`host.docker.internal` с реальным портом прокси.

`.env` и папка `assets` подключаются только для чтения во время запуска.
Они не входят в образ и не передаются в контекст сборки. `.env` читает само
приложение, поэтому многострочные инструкции оплаты остаются в исходном виде.
Пользователь процесса — `app` (UID 10001); на Linux он должен иметь право
читать подключённые файлы. Порты публиковать не нужно: бот использует polling.

Для процессов браузера включены `init: true` и 1 ГБ общей памяти `/dev/shm`.
Это конфигурация для Chromium с учётом [рекомендаций Playwright](https://playwright.dev/python/docs/docker).
Параметры перезапуска и подключения файлов описаны в
[документации Docker Compose](https://docs.docker.com/reference/compose-file/services/).

## База и перезапуск

SQLite хранится в именованном томе `houseradar_data`, включая пользователей,
оплаты, трекеры и увиденные объявления. Пересборка контейнера сохраняет том.
Там же сохраняется `/data/housekg.browser-state.json` с cookies и localStorage
сессии House.kg. По умолчанию включён экономный режим только HTML. Если ранее
в `.env` было `HOUSE_BROWSER_MODE=browser`, замените на `HOUSE_BROWSER_MODE=html`.
Полная загрузка страницы остаётся доступна через значение `browser`. Диапазон пауз задают
`HOUSE_DELAY_MIN_SECONDS=2` и `HOUSE_DELAY_MAX_SECONDS=5`.
При первом запуске с новым томом база будет пустой; локальный `housekg.db`
из папки проекта автоматически не переносится.

Для переноса существующей базы сначала остановите старого бота и сделайте
согласованную резервную копию через SQLite backup API (включая данные WAL).
Восстановите копию как `/data/housekg.db` в томе с владельцем UID/GID 10001:10001
до запуска контейнерного бота. Не запускайте две копии бота с одним токеном.

```sh
# Состояние
docker compose ps

# Применить изменения кода
docker compose up -d --build

# Перечитать изменённый .env, в том числе заменённый редактором файл
docker compose up -d --force-recreate

# Остановить контейнеры, сохранив базу
docker compose down
```

`docker compose down -v` удаляет и том с базой — для обычного обновления
эту команду не используйте. Логи ограничены тремя файлами по 10 МБ.
После сбоя процесс автоматически перезапускается; после перезагрузки хоста
он поднимется, когда запустится Docker, если сервис не был остановлен вручную.

Сон или выключение Windows останавливает и выполнение контейнеров. Для проверки
каждые 10 минут компьютер с Docker должен оставаться включённым и бодрствующим.
Перезапуск контейнера не позволяет выполнять проверки во время сна хоста.

## Проверка образа

```sh
docker compose config --quiet
docker build --target test -t houseradar:test .
docker compose build
docker run --rm --init houseradar:local --help
```

Цель `test` запускает все unit/integration-тесты, затем проверяет Chromium
на локальном HTTP-сервере: только HTML в режиме по умолчанию, JavaScript/CSS/HTTP-кеш
в дополнительном режиме `browser`, сохранение сессии. Проверяется и запись SQLite
с WAL в `/data` от имени `app`.
Проверка не использует Telegram, House.kg или настоящие реквизиты.
Рабочая цель `runtime` не включает тестовые файлы.

Те же проверки настроены в `.github/workflows/docker.yml` для push в `main`,
pull request и ручного запуска. Workflow собирает и проверяет образ; публикации
в registry и запуска рабочего бота в CI нет.

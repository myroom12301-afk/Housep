# Перенос HouseRadar на Linux-сервер

Нужны работающий Docker Engine и команда `docker compose`. Хост должен иметь
исходящий HTTPS-доступ к Telegram, House.kg, Docker Hub, PyPI и CDN Playwright
(последние три нужны для сборки). Входящие порты, домен, nginx и отдельный Python
на сервере не требуются. Проверки выполняются каждые 10 минут от начала цикла,
при длительном обходе циклы идут последовательно без наложения. Логи — в UTC,
сроки подписок и напоминания рассчитываются по Бишкеку независимо от TZ сервера.

## Файлы и настройки

Код, Docker-файлы и инструкция находятся в ветке `main` репозитория
[Housep](https://github.com/myroom12301-afk/Housep). Секретный `.env`, платёжный QR
и база данных исключены из Git; их нужно передать отдельно по SSH/SFTP.

На сервере перейдите в уже подготовленную папку проекта. В примерах
`/your/project/folder` нужно заменить её реальным путём:

```sh
cd /your/project/folder
git clone https://github.com/myroom12301-afk/Housep.git .
docker version
docker compose version
```

Команда `git clone ... .` предназначена для пустой папки. Если это уже клон
репозитория, используйте `git pull --ff-only origin main`. Если папка занята
другими файлами, создайте внутри отдельную папку для клона. Альтернатива Git —
распаковать актуальный `dist/housep-server.tar.gz` из рабочей папки командой
`tar -xzf housep-server.tar.gz`; архив также не содержит секретов, QR и базы.

Загрузите ваш `.env` в эту папку, а `assets/payment-qr.jpeg` — в папку `assets`.
Для нового бота вместо готового `.env` можно скопировать `.env.example` и заполнить
токен, ADMIN_ID и реквизиты. Для переноса текущего бота оставьте прежний токен.

```dotenv
BOT_TOKEN=ваш_токен
ADMIN_ID=ваш_числовой_Telegram_ID
CHECK_INTERVAL_MINUTES=10
HOUSE_PAGES=8
BROWSER_CHANNEL=
DB_PATH=/data/housekg.db
QR_IMAGE_PATH=assets/payment-qr.jpeg
TG_PROXY=
```

Сохраните также свои `PAYMENT_DETAILS`, контакты и цены. Если QR не используется,
оставьте `QR_IMAGE_PATH=`. Прокси нужен только при недоступном прямом подключении
к Telegram; адрес локального Windows-прокси на сервере не заработает.
Compose сам задаёт контейнерные DB_PATH и BROWSER_CHANNEL.

Контейнер работает с UID/GID 10001. Настройте права на подключаемые файлы:

```sh
sudo chgrp 10001 .env assets
chmod 640 .env
chmod 750 assets
if [ -f assets/payment-qr.jpeg ]; then
  sudo chgrp 10001 assets/payment-qr.jpeg
  chmod 640 assets/payment-qr.jpeg
fi
```

Если файл имеет другое имя, замените его и в командах, и в `.env`.

## Сборка и проверка до запуска

```sh
docker compose config --quiet
docker compose build
docker compose run --rm --no-deps --entrypoint python bot /app/docker/preflight.py
```

Проверка читает настройки и QR, проверяет формат токена, запись временной SQLite
в том и запуск Chromium. Она не отправляет сообщения и не создаёт рабочую базу.
Строка `PASS` подтверждает локальную готовность контейнера, но не проверяет
действительность токена или доступность внешних сервисов с этого сервера.

Проверка Telegram API и установленных меню без отправки сообщений:

```sh
docker compose run --rm --no-deps --entrypoint python bot -m housekg.telegram_check --env-file /app/.env
```

Меню команд создаются при обычном запуске бота; на новом токене сначала выполните
запуск и `/start` от администратора. Для явной отправки тестового экрана и QR только
на `ADMIN_ID` добавьте `--send`. Проверка не открывает рабочую БД и не обрабатывает
пользовательские обновления. Кириллица проверяется по ответам самого Telegram.
На Windows запускайте этот модуль из файла UTF-8, а не передавайте русский текст
в Python через PowerShell-конвейер с системной кодировкой.

При желании проверьте доступ к нужному поиску без Telegram и рабочей базы:

```sh
docker compose run --rm --no-deps bot --inspect --pages 1 --details 1 --url 'https://www.house.kg/kupit-kvartiru?region=1&is_owner=1&sort_by=created_date+desc'
```

## Перенос текущей базы — до первого запуска на сервере

Иначе сервер начнёт с пустой базы: без подписок и существующих трекеров. Перенос
сохраняет также уже увиденные ID, чтобы не повторять первое заполнение.

Когда сервер уже собран и готов, выполните **на старом Windows-компьютере**, из
папки проекта (Docker Desktop должен быть открыт):

```powershell
New-Item -ItemType Directory -Force backups | Out-Null
docker compose stop bot
docker compose run --rm --no-deps --user 0:0 --volume ./backups:/backup --volume ./db/backup.py:/tmp/db-backup.py:ro --entrypoint python bot /tmp/db-backup.py /data/housekg.db /backup/housekg-transfer.db
```

Helper читает источник через SQLite backup API, включая зафиксированные записи
WAL, и проверяет целостность. Если выходной файл уже существует, команда завершится
ошибкой без перезаписи: выберите другое имя. Локальный бот после этого оставьте
остановленным, иначе на двух машинах будет один Telegram polling-токен, а копия
базы начнёт расходиться с оригиналом.

Перенесите `backups/housekg-transfer.db` на сервер в такую же папку `backups`.
Затем выполните **на сервере**:

```sh
sudo chgrp 10001 backups backups/housekg-transfer.db
chmod 750 backups
chmod 640 backups/housekg-transfer.db
docker compose run --rm --no-deps --volume ./backups:/backup:ro --entrypoint python bot -m db.backup /backup/housekg-transfer.db /data/housekg.db
```

Копирование создаёт рабочую базу от имени пользователя `app`. Если она уже есть,
импорт откажется её перезаписывать. Не удаляйте существующую базу ради повторного
импорта: сначала выясните, какой экземпляр содержит актуальные данные.

SQLite backup API описан в [документации Python](https://docs.python.org/3/library/sqlite3.html#sqlite3.Connection.backup).

## Запуск и обслуживание

```sh
docker compose up -d --no-build
docker compose ps
docker compose logs -f --tail=100 bot
```

После запуска в логах должны появиться `Start polling` и
`Начало обхода: трекеров=..., интервал=10 мин`. По завершении обхода — длительность
и ожидание до следующего. Если трекеров 0, проверьте импорт базы, активную подписку
и отсутствие паузы у нужного трекера. Фото/чеки Telegram остаются доступными по
file_id при использовании прежнего токена.

SQLite хранится в томе `houseradar_data`, а не в контейнере. Обычная пересборка и
`docker compose down` сохраняют том. `docker compose down -v` удаляет его —
не используйте эту команду для обновления. См. [Docker volumes](https://docs.docker.com/engine/storage/volumes/).

Для обновления кода:

```sh
git pull --ff-only origin main
docker compose build
docker compose up -d --no-build
```

После изменения только `.env`: `docker compose up -d --force-recreate --no-build`.
Первичная сборка скачивает Python, библиотеки и Chromium. При последующих изменениях
только кода зависимости и браузер берутся из Docker-кэша.

`restart: unless-stopped` перезапускает упавший процесс. Для запуска после перезагрузки
сервера должен автоматически стартовать сам Docker; если контейнер остановлен
вручную, запустите его командой `docker compose up -d`. См.
[правила перезапуска Docker](https://docs.docker.com/engine/containers/start-containers-automatically/).

Для новой резервной копии на сервере:

```sh
mkdir -p backups
docker compose run --rm --no-deps --user 0:0 --volume ./backups:/backup --entrypoint python bot -m db.backup /data/housekg.db /backup/housekg-backup-$(date -u +%Y%m%dT%H%M%SZ).db
```

Для обычной резервной копии останавливать бот не обязательно. При окончательном
переносе остановка нужна, чтобы не потерять изменения после создания снимка.
Храните копию также вне этого сервера: один локальный том не защищает от потери диска.

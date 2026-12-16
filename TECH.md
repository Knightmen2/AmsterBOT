# AmsterBOT — технический документ

Актуально для репозитория **Knightmen2/AmsterBOT** и локальной копии  
`C:\Users\bober\Downloads\tg_botamstercheats`.

Бэкап старой версии (до большой админки):  
`C:\Users\bober\Downloads\амстерчит бот бэкап`.

---

## 1. Где что лежит

| Что | Где |
|-----|-----|
| Код бота | `main.py` (один файл) |
| Зависимости | `requirements.txt` (`aiogram`, `aiosqlite`, `turso_serverless`) |
| Хостинг | **Bothost** (Python, GitHub `Knightmen2/AmsterBOT`) |
| Репозиторий | https://github.com/Knightmen2/AmsterBOT |
| База (прод) | **Turso** через `TURSO_DATABASE_URL` + `TURSO_AUTH_TOKEN` |
| База (локально) | `bot.db` рядом с `main.py`, если Turso не задан |
| Обязательный канал | ID `-1001200332719`, кнопка `https://t.me/+d3oWQOlocNMzM2Uy` |
| Админы | env `ADMIN_IDS` / дефолт в коде |

Локальный запуск:

```text
pip install -r requirements.txt
set BOT_TOKEN=...
set ADMIN_IDS=7479229021,823427049
python main.py
```

После правок: закоммитить в `AmsterBOT` → Bothost подтянет `main` → **перезапуск бота** в панели Bothost.

---

## 2. Как устроен бот (механика)

### Пользователь

1. Открывает `t.me/<бот>?start=<file_hash>`.
2. Бот берёт файл из таблицы `files`.
3. Собирает список каналов:
   - всегда обязательный AmsterCheats (ID);
   - если файл админа (`use_global_channels=1`) — доп. каналы из `channels` где `owner_id IS NULL`;
   - если файл субадмина (`use_global_channels=0`) — доп. каналы из `channels` где `owner_id = автор файла`.
4. Проверяет `get_chat_member`. Не подписан → кнопки + «Проверить подписку».
5. Подписан → отдаёт контент (`copy_message` или send_*), пишет в `file_downloads`.

### Админ (`/admin`)

- Статистика: юзеры / **за сегодня (24ч)** / субадмины / каналы / файлы / самый скачиваемый.
- Кнопки правят **одно** сообщение (не спамят чат).
- **Рассылка** — как старый `/ad`.
- **Субадмины** — добавить/удалить/лимит по `@username` или ID.
- **Каналы** — добавить (ссылка/ID/пост → права invite → цель / название кнопки).
  - клик по каналу → **Изменить** цель / пауза / удалить.
- Бот сам создаёт invite с именем **`amster bot` без `member_limit`**.
- Прогресс: `channel_joins` + прирост `get_chat_member_count` относительно `members_baseline`.
- При выполнении цели: канал удаляется, invite отзывается, уведомление админу/`added_by`.
- `/get <file_hash>` — статистика файла + **готовая ссылка**.
- Загрузка: просто прислать файл/текст в личку (когда нет активного FSM).

### Субадмин / партнёр (`/admin`)

- Лимит файлов `used/limit`.
- Раздел **«Каналы»** — общий пул на все файлы субадмина (`channels.owner_id`).
- Добавить файл — **без** запроса каналов; используются каналы кабинета + AmsterCheats.
- `/get <file_hash>` только для **своих** файлов: каналы пула + счётчики + ссылка.
- `/support` — поддержка + кнопка на администратора.

---

## 3. Таблицы БД (не ломать руками без бэкапа)

| Таблица | Назначение |
|--------|------------|
| `files` | Контент: `file_hash`, тип, caption, owner, `use_global_channels` |
| `channels` | Доп. каналы: `owner_id NULL` = админ, иначе пул субадмина; invite/goal/pause/title |
| `file_channels` | Legacy (до общего пула); новые файлы субадмина опираются на `channels.owner_id` |
| `users` | Кто писал боту (рассылка / статистика) |
| `sub_admins` | Партнёры: `file_limit`, `files_count` |
| `meta` | Ключи `invite:<channel>` и служебные флаги |
| `file_downloads` | Кто получил файл (уникально user+hash) |
| `channel_joins` | Кто прошёл проверку подписки на канал через бота |

`subscriber_goal = NULL` → безлимит (старые каналы тоже так).  
Обязательный AmsterCheats **не хранится** в `channels` и **не удаляется**.

---

## 4. Обслуживание «если что»

### Бот не отвечает / Conflict

1. Bothost → один инстанс, остальные polling выключить (Render и т.п.).
2. Перезапуск на Bothost.
3. Логи: ошибки `TelegramConflictError` = два процесса с одним токеном.

### Не проверяет подписку

- Бот должен быть **админом** канала.
- Для новых каналов с заданием — право **«пригласительные ссылки»**.
- Для закрытого канала проверка только по **числовому ID**, не по `@username`.

### Ссылка «лимит исчерпан» / канал пропал у админа, но у юзера ещё в кнопках

Исправлено в логике: invite **без** `member_limit`, при выполнении цели канал **purge** + revoke.  
Если старые битые ссылки остались — перезапусти бота (на старте `refresh_goal_invites_unlimited` пересоздаёт invite). Либо удали канал в админке и добавь заново.

### Не добавляется канал

- Проверь, что бот админ с правом invite.
- `@amstercheats` в чёрном списке `_REMOVED_CHANNELS` (обязательный идёт по ID).
- Смотри ответ бота — там текст ошибки API.

### База «обнулилась»

На Bothost без Turso файл `bot.db` может пропасть при редеплое.  
Должны быть env: `TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN`.

### Откат на старую версию

Скопировать `main.py` из `амстерчит бот бэкап` в AmsterBOT и запушить, либо `git checkout` нужного коммита.

---

## 5. Типовой фикс механик самому

1. Клонировать/открыть `tg_botamstercheats` или `AmsterBOT`.
2. Править только `main.py` (или миграции в `init_db`).
3. Проверка: `python -m py_compile main.py`.
4. Скопировать в `AmsterBOT`, `git commit`, `git push origin main`.
5. Bothost → Restart.
6. Проверить: `/admin` → Каналы → добавить тестовый канал с целью 2 → подписаться двумя аккаунтами → канал должен исчезнуть из списка **и** из кнопок «подпишись» у третьего аккаунта.

Ключевые функции в коде:

- `create_amster_invite` — создание ссылки без лимита  
- `refresh_channel_joined` / `prune_completed_*` / `purge_channel_everywhere` — прогресс и снятие канала  
- `check_subscriptions` / `channels_for_file` / `deliver_or_gate` — выдача файла  
- `show_admin_home` / `show_channels_panel` / `show_subadmins_panel` — UI админки  
- `file_stats_text` — `/get`

---

## 6. Команды

**Главный админ:** `/admin`, `/get <hash>`, `/ad`, `/cancel`, `/start`  
(старые `/addchannel`, `/setadmin`, … ещё работают, но основное — кнопки)

**Субадмин:** `/admin`, `/get <hash>`, `/cancel`, `/start`

**Юзер:** только ссылка `?start=`

---

## 7. Чего не делать

- Не задавать `member_limit` у invite и не вызывать `edit_chat_invite_link` «ради счётчика».
- Не удалять обязательный канал из кода/`MANDATORY_CHANNELS`.
- Не коммитить `.env` с токенами.
- Не гонять два polling на одном `BOT_TOKEN`.

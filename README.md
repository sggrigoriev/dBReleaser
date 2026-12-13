# DBR — Database Release & Registry

**DBR** — инструмент (CLI-утилита + веб-портал на FastAPI) для управления версиями, задачами, зависимостями и релизами PostgreSQL с привязкой к задачам Jira.

## Ключевые возможности
* **Атомарное хранение DDL (`objects/`):** первичный дамп распиливается на отдельные файлы объектов. Циклические ссылки (внешние ключи, триггеры, индексы) выносятся в отдельные файлы и подключаются в конце основного объекта через теги `-- @dbr-ref:`.
* **Разделение наката и отката (`-- @dbr-up` / `-- @dbr-down`):** в релиз попадает только секция наката (DDL + DML). Эталонные файлы в `objects/` обновляются автоматически через AST-парсер (`pglast`), при этом манипуляции с данными (`INSERT/UPDATE/DELETE`) в эталонный DDL не попадают.
* **Граф зависимостей:** система автоматически отслеживает связи между объектами (`USES_TABLE`, `CALLS_FUNC`, `TRIGGER_FUNC`, `CHECK_FUNC`) и собирает полную схему БД в строгом топологическом порядке.
* **Защита от перегрузок:** утилита блокирует работу с одноимёнными функциями PostgreSQL с разными наборами параметров, чтобы избежать неоднозначности при обновлении файлов.
* **Машина состояний релизов:** триггеры PostgreSQL в схеме `dbr_meta` запрещают изменять состав релиза после перевода в статус `FROZEN` или `DEPLOYED`.

---

## 1. Установка и настройка окружения

### Установка CLI-утилиты через `pipx`
    cd dbr-tool
    pipx install -e .

### Конфигурация подключений (`dbr.ini`)
Скопируйте шаблон конфигурации и укажите реальные параметры подключения к вашим БД (файл `dbr.ini` добавлен в `.gitignore`):

    cp dbr.ini.example dbr.ini

Поиск `dbr.ini` выполняется в следующем порядке:
1. Путь из флага `-c / --config`
2. Переменная окружения `DBR_CONFIG`
3. Файл `./dbr.ini` в текущей директории
4. Файл `~/.config/dbr/dbr.ini`

Переключение профилей при запуске:

    dbr status                  # профиль по умолчанию ([default] -> dev)
    dbr --env staging status    # профиль [staging]
    dbr -c /etc/dbr.ini status  # явный путь к конфигу

---

## 2. Первичная инициализация новой БД

### Шаг 1. Развёртывание системной схемы `dbr_meta`
    psql "postgresql://user:pass@host:5432/dbname" -f dbr-tool/schema.sql

### Шаг 2. Импорт существующей схемы БД в репозиторий
    pg_dump -s -n public "postgresql://user:pass@host:5432/dbname" > initial_dump.sql
    dbr object init-from-dump initial_dump.sql

---

## 3. Ежедневный цикл работы с задачами

### Создание задачи
    dbr task new PROJ-101 -u "https://company.ru" -d "Добавление статуса заказа"

В директории `repo_dir/tasks/` создаётся шаблон `PROJ-101.sql`:

    -- Jira: https://company.ru
    -- Task: PROJ-101
    -- Description: Добавление статуса заказа

    -- @dbr-up
    ALTER TABLE public.orders ADD COLUMN priority int DEFAULT 1;
    INSERT INTO public.order_statuses (code, title) VALUES ('URGENT', 'Срочный');

    -- @dbr-down
    DELETE FROM public.order_statuses WHERE code = 'URGENT';
    ALTER TABLE public.orders DROP COLUMN priority;

*(Если в блоке `-- @dbr-up` есть изменения данных (DML), блок `-- @dbr-down` с откатом данных обязателен).*

### Накатка на DEV и регистрация
    dbr task apply PROJ-101      # выполняет @dbr-up на DEV, переводит в статус TESTING
    dbr task register PROJ-101   # обновляет эталонные DDL, пересчитывает зависимости, статус -> REGISTERED

### Исправления в задаче
* **Доработка поверх (Patch / Amend):** создайте `repo_dir/tasks/PROJ-101_fix1.sql` с блоками `-- @dbr-up` и `-- @dbr-down`, затем выполните:

      dbr task apply PROJ-101 --patch
      dbr task register PROJ-101

* **Полная отмена задачи (Revert):** откатывает все патчи в обратном порядке (DDL и DML), восстанавливает `objects/` и помечает задачу `REVERTED`:

      dbr task revert PROJ-101

---

## 4. Работа с релизами и объектами

    # Сводка по активным задачам и релизам
    dbr status

    # Создать релиз (по умолчанию включает все свободные задачи в статусе REGISTERED)
    dbr release create v1.2.0
    dbr release create v1.2.0 -e PROJ-105

    # Изменить состав (только в статусе DRAFT)
    dbr release add-task v1.2.0 PROJ-105
    dbr release remove-task v1.2.0 PROJ-101

    # Собрать итоговый SQL-скрипт релиза (только блоки @dbr-up)
    dbr release build v1.2.0 -o release_v1.2.0.sql

    # Смена статуса релиза (FROZEN, DEPLOYED, CANCELLED)
    dbr release set-status v1.2.0 FROZEN
    dbr release set-status v1.2.0 DEPLOYED

    # Работа с объектами и графом зависимостей
    dbr object get public.orders             # полный DDL объекта со всеми ссылками @dbr-ref
    dbr object deps public.orders            # входящие и исходящие зависимости объекта
    dbr object build-all -o full_schema.sql  # полная схема БД в топологическом порядке

---

## 5. Веб-портал и REST API

    dbr web
    # Или для конкретного профиля и порта:
    dbr --env staging web --host 0.0.0.0 --port 8080

* **Веб-интерфейс:** `http://127.0.0.1:8000/`
* **Документация Swagger UI:** `http://127.0.0.1:8000/docs`

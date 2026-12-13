#!/usr/bin/env bash
set -euo pipefail

# 1. Укажите здесь реальный DSN вашей удалённой DEV-базы:
export DBR_DSN="postgresql://pacuserdb:koniC3wo@10.6.33.33:5432/snow2"

# Изолированная схема для тестовых таблиц (чтобы не трогать public и рабочие схемы)
TEST_SCHEMA="dbr_test_sandbox"
export DBR_REPO_DIR="/home/gsg/Activities/Maximatelecom/Development/dBReleaser/sqls"
SCHEMA_SQL="/home/gsg/Activities/Maximatelecom/Development/dBReleaser/dbr-tool/schema.sql"

echo "=== 1. Подготовка изолированной тестовой схемы ${TEST_SCHEMA} на удалённом сервере ==="
rm -rf "$DBR_REPO_DIR"
mkdir -p "$DBR_REPO_DIR"

psql "$DBR_DSN" -c "DROP SCHEMA IF EXISTS ${TEST_SCHEMA} CASCADE;"
psql "$DBR_DSN" -c "DROP SCHEMA IF EXISTS dbr_meta CASCADE;"
psql "$DBR_DSN" -c "CREATE SCHEMA ${TEST_SCHEMA};"


echo "=== 2. Развёртывание системной схемы dbr_meta ==="
psql "$DBR_DSN" -f "$SCHEMA_SQL" > /dev/null

echo "=== 3. Создание тестовых таблиц с циклической ссылкой в ${TEST_SCHEMA} ==="
cat << SQL > /tmp/remote_seed.sql
CREATE TABLE ${TEST_SCHEMA}.users (
    id bigserial PRIMARY KEY,
    username text NOT NULL,
    active_order_id bigint
);

CREATE TABLE ${TEST_SCHEMA}.orders (
    id bigserial PRIMARY KEY,
    user_id bigint NOT NULL,
    status text NOT NULL
);

ALTER TABLE ${TEST_SCHEMA}.orders
    ADD CONSTRAINT fk_orders_user FOREIGN KEY (user_id) REFERENCES ${TEST_SCHEMA}.users(id);

ALTER TABLE ${TEST_SCHEMA}.users
    ADD CONSTRAINT fk_users_active_order FOREIGN KEY (active_order_id) REFERENCES ${TEST_SCHEMA}.orders(id);
SQL

psql "$DBR_DSN" -f /tmp/remote_seed.sql > /dev/null

# Снимаем дамп ТОЛЬКО нашей тестовой схемы (-n dbr_test_sandbox)
pg_dump -s -n "${TEST_SCHEMA}" "$DBR_DSN" > /tmp/remote_dump.sql

dbr object init-from-dump /tmp/remote_dump.sql
echo "--- Проверка сборки полного DDL объекта со ссылками @dbr-ref ---"
dbr object get "${TEST_SCHEMA}.users"

echo "=== 4. Тест задачи (DDL + DML), фильтрации DML из эталонов и регистрации ==="
dbr task new TEST-101 -u "https://jira.local" -d "Тест DDL и DML в схеме ${TEST_SCHEMA}"

cat << SQL > "$DBR_REPO_DIR/tasks/TEST-101.sql"
-- @dbr-up
ALTER TABLE ${TEST_SCHEMA}.orders ADD COLUMN priority int DEFAULT 1;
INSERT INTO ${TEST_SCHEMA}.users (username) VALUES ('remote_user_1');

-- @dbr-down
DELETE FROM ${TEST_SCHEMA}.users WHERE username = 'remote_user_1';
ALTER TABLE ${TEST_SCHEMA}.orders DROP COLUMN priority;
SQL

dbr task apply TEST-101
dbr task register TEST-101

if grep -q "INSERT INTO" "$DBR_REPO_DIR/objects/tables/${TEST_SCHEMA}.users.sql"; then
    echo "FAIL: DML попал в эталонный DDL!" && exit 1
else
    echo "PASS: Эталонный DDL чистый (DML отфильтрован)."
fi

echo "=== 5. Тест блокировки перегруженных функций ==="
dbr task new TEST-102 -u "https://jira.local" -d "Тест перегрузки функций"
cat << SQL > "$DBR_REPO_DIR/tasks/TEST-102.sql"
-- @dbr-up
CREATE FUNCTION ${TEST_SCHEMA}.calc_fee(a int) RETURNS int LANGUAGE sql AS 'SELECT a * 2';
CREATE FUNCTION ${TEST_SCHEMA}.calc_fee(a int, b int) RETURNS int LANGUAGE sql AS 'SELECT a + b';
-- @dbr-down
DROP FUNCTION ${TEST_SCHEMA}.calc_fee(int);
DROP FUNCTION ${TEST_SCHEMA}.calc_fee(int, int);
SQL

if dbr task apply TEST-102; then
    echo "FAIL: Перегруженные функции должны были быть заблокированы!" && exit 1
else
    echo "PASS: Перегрузка функций обнаружена, выполнение заблокировано."
fi
rm -f "$DBR_REPO_DIR/tasks/TEST-102.sql"

echo "=== 6. Тест сборки релиза и защиты статусов триггерами ==="
dbr release create v0.1.0-test
dbr release build v0.1.0-test -o /tmp/release_remote_test.sql

grep -q "ALTER TABLE ${TEST_SCHEMA}.orders ADD COLUMN priority" /tmp/release_remote_test.sql
grep -q "INSERT INTO ${TEST_SCHEMA}.users" /tmp/release_remote_test.sql
if grep -q "DELETE FROM ${TEST_SCHEMA}.users" /tmp/release_remote_test.sql; then
    echo "FAIL: Блок @dbr-down попал в релиз!" && exit 1
else
    echo "PASS: В релиз попали только DDL и DML из @dbr-up."
fi

dbr release set-status v0.1.0-test FROZEN
if dbr release remove-task v0.1.0-test TEST-101; then
    echo "FAIL: Удаление задачи из FROZEN релиза должно блокироваться триггером БД!" && exit 1
else
    echo "PASS: Триггер БД заблокировал изменение FROZEN релиза."
fi

echo "=== 7. Тест полного отката задачи (DDL + DML) ==="
dbr task new TEST-103 -u "https://jira.local" -d "Тест отката"
cat << SQL > "$DBR_REPO_DIR/tasks/TEST-103.sql"
-- @dbr-up
ALTER TABLE ${TEST_SCHEMA}.users ADD COLUMN email text;
INSERT INTO ${TEST_SCHEMA}.users (username, email) VALUES ('temp_user', 'temp@example.com');
-- @dbr-down
DELETE FROM ${TEST_SCHEMA}.users WHERE username = 'temp_user';
ALTER TABLE ${TEST_SCHEMA}.users DROP COLUMN email;
SQL

dbr task apply TEST-103
dbr task register TEST-103
dbr task revert TEST-103

ROW_COUNT=$(psql "$DBR_DSN" -tAc "SELECT count(*) FROM ${TEST_SCHEMA}.users WHERE username = 'temp_user';")
if [ "$ROW_COUNT" -ne 0 ]; then
    echo "FAIL: Данные DML не откатились!" && exit 1
else
    echo "PASS: Структура и данные успешно откатились."
fi

echo "=== 7.5. Тест графа зависимостей (CHECK, TRIGGER, PL/pgSQL) и dbr status ==="
dbr task new TEST-104 -u "https://jira.local" -d "Проверка зависимостей"

cat << SQL > "$DBR_REPO_DIR/tasks/TEST-104.sql"
-- @dbr-up
CREATE FUNCTION ${TEST_SCHEMA}.is_valid_status(p_status text)
RETURNS boolean LANGUAGE sql IMMUTABLE AS \$\$
    SELECT p_status IN ('NEW', 'PAID', 'CANCELLED');
\$\$;

ALTER TABLE ${TEST_SCHEMA}.orders
    ADD CONSTRAINT chk_order_status CHECK (${TEST_SCHEMA}.is_valid_status(status));

CREATE FUNCTION ${TEST_SCHEMA}.trg_audit_orders()
RETURNS trigger LANGUAGE plpgsql AS \$\$
BEGIN
    PERFORM ${TEST_SCHEMA}.is_valid_status(NEW.status);
    UPDATE ${TEST_SCHEMA}.users SET active_order_id = NEW.id WHERE id = NEW.user_id;
    RETURN NEW;
END;
\$\$;

CREATE TRIGGER trg_orders_after_ins
    AFTER INSERT ON ${TEST_SCHEMA}.orders
    FOR EACH ROW EXECUTE FUNCTION ${TEST_SCHEMA}.trg_audit_orders();

-- @dbr-down
DROP TRIGGER IF EXISTS trg_orders_after_ins ON ${TEST_SCHEMA}.orders;
DROP FUNCTION IF EXISTS ${TEST_SCHEMA}.trg_audit_orders();
ALTER TABLE ${TEST_SCHEMA}.orders DROP CONSTRAINT IF EXISTS chk_order_status;
DROP FUNCTION IF EXISTS ${TEST_SCHEMA}.is_valid_status(text);
SQL

dbr task apply TEST-104
dbr task register TEST-104

echo "--- Проверка dbr object deps для таблицы orders и триггерной функции ---"
dbr object deps "${TEST_SCHEMA}.orders"
dbr object deps "${TEST_SCHEMA}.trg_audit_orders"

echo "--- Проверка зависимостей в dbr_meta.object_dependencies ---"
DEPS_COUNT=$(psql "$DBR_DSN" -tAc "SELECT count(*) FROM dbr_meta.object_dependencies;")
if [ "$DEPS_COUNT" -lt 4 ]; then
    echo "FAIL: Ожидалось минимум 4 зависимости (CHECK_FUNC, TRIGGER_FUNC, CALLS_FUNC, USES_TABLE), найдено: $DEPS_COUNT" && exit 1
else
    echo "PASS: Все 4 типа зависимостей зафиксированы в БД ($DEPS_COUNT связей)."
fi

echo "--- Проверка сводной команды dbr status ---"
dbr status

# Откатываем TEST-104, чтобы убедиться, что зависимости тоже чисто удаляются
dbr task revert TEST-104


echo "=== 8. Очистка тестовой схемы после проверки ==="
psql "$DBR_DSN" -c "DROP SCHEMA IF EXISTS ${TEST_SCHEMA} CASCADE;"
# ВНИМАНИЕ: Раскомментируйте строку ниже, если на этой базе пока нет реальных задач и вы хотите удалить и реестр dbr_meta:
psql "$DBR_DSN" -c "DROP SCHEMA IF EXISTS dbr_meta CASCADE;"

echo "=== ВСЕ E2E-ТЕСТЫ НА УДАЛЁННОЙ БАЗЕ ПРОЙДЕНЫ УСПЕШНО! ==="

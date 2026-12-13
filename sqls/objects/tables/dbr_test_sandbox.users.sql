CREATE TABLE dbr_test_sandbox.users (id bigint NOT NULL, username text NOT NULL, active_order_id bigint);

-- Вынесенные зависимости объекта:
-- @dbr-ref: constraints/dbr_test_sandbox.users__alter_30433.sql
-- @dbr-ref: constraints/dbr_test_sandbox.users__users_pkey.sql
-- @dbr-ref: constraints/dbr_test_sandbox.users__fk_users_active_order.sql

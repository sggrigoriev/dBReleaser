CREATE TABLE dbr_test_sandbox.orders (id bigint NOT NULL, user_id bigint NOT NULL, status text NOT NULL, priority integer DEFAULT 1);

-- Вынесенные зависимости объекта:
-- @dbr-ref: constraints/dbr_test_sandbox.orders__alter_20046.sql
-- @dbr-ref: constraints/dbr_test_sandbox.orders__orders_pkey.sql
-- @dbr-ref: constraints/dbr_test_sandbox.orders__fk_orders_user.sql
-- @dbr-ref: triggers/dbr_test_sandbox.orders__trg_orders_after_ins.sql

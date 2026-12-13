-- @dbr-up
CREATE FUNCTION dbr_test_sandbox.is_valid_status(p_status text)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
    SELECT p_status IN ('NEW', 'PAID', 'CANCELLED');
$$;

ALTER TABLE dbr_test_sandbox.orders
    ADD CONSTRAINT chk_order_status CHECK (dbr_test_sandbox.is_valid_status(status));

CREATE FUNCTION dbr_test_sandbox.trg_audit_orders()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM dbr_test_sandbox.is_valid_status(NEW.status);
    UPDATE dbr_test_sandbox.users SET active_order_id = NEW.id WHERE id = NEW.user_id;
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_orders_after_ins
    AFTER INSERT ON dbr_test_sandbox.orders
    FOR EACH ROW EXECUTE FUNCTION dbr_test_sandbox.trg_audit_orders();

-- @dbr-down
DROP TRIGGER IF EXISTS trg_orders_after_ins ON dbr_test_sandbox.orders;
DROP FUNCTION IF EXISTS dbr_test_sandbox.trg_audit_orders();
ALTER TABLE dbr_test_sandbox.orders DROP CONSTRAINT IF EXISTS chk_order_status;
DROP FUNCTION IF EXISTS dbr_test_sandbox.is_valid_status(text);

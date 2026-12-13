CREATE FUNCTION dbr_test_sandbox.trg_audit_orders() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM dbr_test_sandbox.is_valid_status(NEW.status);
    UPDATE dbr_test_sandbox.users SET active_order_id = NEW.id WHERE id = NEW.user_id;
    RETURN NEW;
END;
$$;

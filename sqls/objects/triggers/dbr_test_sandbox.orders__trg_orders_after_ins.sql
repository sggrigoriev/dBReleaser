CREATE TRIGGER trg_orders_after_ins AFTER INSERT ON dbr_test_sandbox.orders FOR EACH ROW EXECUTE PROCEDURE dbr_test_sandbox.trg_audit_orders();

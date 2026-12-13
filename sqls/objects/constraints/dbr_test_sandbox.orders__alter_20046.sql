ALTER TABLE ONLY dbr_test_sandbox.orders ALTER COLUMN id SET DEFAULT nextval(CAST('dbr_test_sandbox.orders_id_seq' AS regclass));

ALTER TABLE ONLY dbr_test_sandbox.users ALTER COLUMN id SET DEFAULT nextval(CAST('dbr_test_sandbox.users_id_seq' AS regclass));

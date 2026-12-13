-- @dbr-up
ALTER TABLE dbr_test_sandbox.orders ADD COLUMN priority int DEFAULT 1;
INSERT INTO dbr_test_sandbox.users (username) VALUES ('remote_user_1');

-- @dbr-down
DELETE FROM dbr_test_sandbox.users WHERE username = 'remote_user_1';
ALTER TABLE dbr_test_sandbox.orders DROP COLUMN priority;

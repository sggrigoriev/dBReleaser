-- @dbr-up
ALTER TABLE dbr_test_sandbox.users ADD COLUMN email text;
INSERT INTO dbr_test_sandbox.users (username, email) VALUES ('temp_user', 'temp@example.com');
-- @dbr-down
DELETE FROM dbr_test_sandbox.users WHERE username = 'temp_user';
ALTER TABLE dbr_test_sandbox.users DROP COLUMN email;

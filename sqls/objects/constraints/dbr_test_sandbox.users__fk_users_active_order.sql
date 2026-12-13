ALTER TABLE ONLY dbr_test_sandbox.users ADD CONSTRAINT fk_users_active_order FOREIGN KEY (active_order_id) REFERENCES dbr_test_sandbox.orders (id);

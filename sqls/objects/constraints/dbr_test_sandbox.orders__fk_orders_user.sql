ALTER TABLE ONLY dbr_test_sandbox.orders ADD CONSTRAINT fk_orders_user FOREIGN KEY (user_id) REFERENCES dbr_test_sandbox.users (id);

CREATE FUNCTION dbr_test_sandbox.is_valid_status(p_status text) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
    SELECT p_status IN ('NEW', 'PAID', 'CANCELLED');
$$;

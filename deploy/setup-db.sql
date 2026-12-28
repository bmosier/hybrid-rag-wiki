-- Run as the postgres superuser on CT 201, ONCE, by deploy/setup-db.sh.
-- The password is set separately (ALTER ROLE … PASSWORD) from a value that
-- never leaves the two hosts. ADR 0001, "Postgres and data".
\set ON_ERROR_STOP on

SELECT 'CREATE ROLE zara LOGIN CONNECTION LIMIT 12'
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'zara')\gexec
ALTER ROLE zara CONNECTION LIMIT 12;

-- Owned by postgres, not by the application role: the role cannot drop its own
-- database or the extensions in it.
SELECT 'CREATE DATABASE zara TEMPLATE template0 ENCODING ''UTF8'''
 WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'zara')\gexec
REVOKE ALL ON DATABASE zara FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE zara TO zara;

-- Guard rails on a SHARED instance: nothing this role runs may hold a lock,
-- sit idle in a transaction or run away for long.
ALTER ROLE zara SET statement_timeout = '60s';
ALTER ROLE zara SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE zara SET lock_timeout = '10s';
ALTER ROLE zara IN DATABASE zara SET search_path = zara, ledger, public;

\c zara
-- In `public`, where pgvector-python's register_vector() looks. After a pgvector
-- package upgrade: ALTER EXTENSION vector UPDATE -- the .so is shared with Immich.
CREATE EXTENSION IF NOT EXISTS vector SCHEMA public;
CREATE EXTENSION IF NOT EXISTS pg_trgm SCHEMA public;
CREATE SCHEMA IF NOT EXISTS zara AUTHORIZATION zara;
CREATE SCHEMA IF NOT EXISTS ledger AUTHORIZATION zara;
SELECT extname, extversion FROM pg_extension ORDER BY 1;

"""Postgres: the pool, migrations, and every query the platform runs.

asyncpg (Apache-2.0) rather than psycopg 3 (LGPL-3.0): the house rule prefers
permissive licences, and asyncpg is the faster of the two anyway.
"""

"""Alembic environment used only by `tests.ci_database.migrate`.

It imports no application configuration, reads no `.env` file and no URL: it can
only run on the connection the runner has already verified. The released
`alembic/env.py` is unchanged and is not used here.
"""

from sqlalchemy import text

from alembic import context

connection = context.config.attributes.get("connection")
if connection is None or context.is_offline_mode():
    raise RuntimeError("only the guarded CI bootstrap runner may use this environment")

# As the released environment does: the version table's schema must exist first.
connection.execute(text("CREATE SCHEMA IF NOT EXISTS nexus"))
connection.commit()
context.configure(connection=connection, include_schemas=True, version_table_schema="nexus")
with context.begin_transaction():
    context.run_migrations()

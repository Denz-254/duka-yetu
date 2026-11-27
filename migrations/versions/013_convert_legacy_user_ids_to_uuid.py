"""Convert legacy integer user IDs to UUIDs.

Revision ID: 013
Revises: 012
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect
from sqlalchemy.dialects.postgresql import UUID

revision = "013"
down_revision = "012"
branch_labels = None
depends_on = None


def _quote(name: str) -> str:
    return op.get_bind().dialect.identifier_preparer.quote(name)


def _user_references():
    inspector = inspect(op.get_bind())
    tables = inspector.get_table_names()
    references = []

    for table in tables:
        if table == "users":
            continue

        columns = {column["name"]: column for column in inspector.get_columns(table)}
        foreign_keys = []
        for foreign_key in inspector.get_foreign_keys(table):
            if (
                foreign_key["referred_table"] == "users"
                and foreign_key["referred_columns"] == ["id"]
            ):
                if len(foreign_key["constrained_columns"]) != 1:
                    raise RuntimeError(
                        f"Cannot migrate composite user foreign key on {table}"
                    )
                foreign_keys.append(foreign_key)

        target_columns = {
            foreign_key["constrained_columns"][0] for foreign_key in foreign_keys
        }
        target_columns.update(
            name
            for name, column in columns.items()
            if name == "user_id" and isinstance(column["type"], sa.Integer)
        )

        for column_name in target_columns:
            column = columns.get(column_name)
            if column is None or not isinstance(column["type"], sa.Integer):
                raise RuntimeError(
                    f"User reference {table}.{column_name} is not an integer column"
                )
            matching_keys = [
                foreign_key
                for foreign_key in foreign_keys
                if foreign_key["constrained_columns"] == [column_name]
            ]
            references.append(
                {
                    "table": table,
                    "column": column_name,
                    "nullable": column["nullable"],
                    "foreign_keys": matching_keys,
                    "primary_key": inspector.get_pk_constraint(table),
                    "indexes": [
                        index
                        for index in inspector.get_indexes(table)
                        if index.get("column_names") == [column_name]
                        and not index.get("duplicates_constraint")
                    ],
                }
            )

    return references


def upgrade() -> None:
    inspector = inspect(op.get_bind())
    users_columns = {column["name"]: column for column in inspector.get_columns("users")}
    user_id = users_columns.get("id")
    if user_id is None or not isinstance(user_id["type"], sa.Integer):
        return

    references = _user_references()
    primary_keys = {}
    for reference in references:
        primary_key = reference["primary_key"]
        if reference["column"] in primary_key["constrained_columns"]:
            primary_keys[reference["table"]] = primary_key
    for table, primary_key in primary_keys.items():
        if not primary_key["name"]:
            raise RuntimeError(f"Cannot migrate unnamed primary key on {table}")
        op.drop_constraint(primary_key["name"], table, type_="primary")

    op.add_column(
        "users",
        sa.Column(
            "id_uuid",
            UUID(as_uuid=True),
            nullable=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
    )
    op.execute(sa.text('UPDATE users SET id_uuid = gen_random_uuid() WHERE id_uuid IS NULL'))

    for reference in references:
        table = reference["table"]
        column = reference["column"]
        temp_column = f"{column}_uuid_migration"
        quoted_table = _quote(table)
        quoted_column = _quote(column)
        quoted_temp = _quote(temp_column)

        for foreign_key in reference["foreign_keys"]:
            op.drop_constraint(foreign_key["name"], table, type_="foreignkey")
        for index in reference["indexes"]:
            op.drop_index(index["name"], table_name=table)

        op.add_column(table, sa.Column(temp_column, UUID(as_uuid=True), nullable=True))
        op.execute(
            sa.text(
                f"UPDATE {quoted_table} AS child "
                f"SET {quoted_temp} = parent.id_uuid "
                f"FROM users AS parent "
                f"WHERE child.{quoted_column} = parent.id"
            )
        )
        op.execute(
            sa.text(
                f"DO $$ BEGIN "
                f"IF EXISTS (SELECT 1 FROM {quoted_table} "
                f"WHERE {quoted_column} IS NOT NULL AND {quoted_temp} IS NULL) THEN "
                f"RAISE EXCEPTION 'Orphaned user reference in {table}.{column}'; "
                f"END IF; END $$;"
            )
        )
        op.alter_column(table, column, new_column_name=f"{column}_legacy")
        op.alter_column(table, f"{column}_legacy", nullable=True)
        op.alter_column(table, temp_column, new_column_name=column)
        if not reference["nullable"]:
            op.alter_column(table, column, nullable=False)
        for index in reference["indexes"]:
            op.create_index(
                index["name"],
                table,
                [column],
                unique=index["unique"],
                **index.get("dialect_options", {}),
            )

    for table, primary_key in primary_keys.items():
        op.create_primary_key(
            primary_key["name"],
            table,
            primary_key["constrained_columns"],
        )

    primary_key = inspector.get_pk_constraint("users")
    if primary_key["name"]:
        op.drop_constraint(primary_key["name"], "users", type_="primary")
    op.alter_column("users", "id", new_column_name="legacy_id")
    op.alter_column("users", "legacy_id", nullable=True)
    op.alter_column("users", "id_uuid", new_column_name="id")
    op.alter_column("users", "id", server_default=None, nullable=False)
    op.create_primary_key("users_pkey", "users", ["id"])
    op.create_unique_constraint("uq_users_legacy_id", "users", ["legacy_id"])

    for reference in references:
        for foreign_key in reference["foreign_keys"]:
            op.create_foreign_key(
                foreign_key["name"],
                reference["table"],
                "users",
                [reference["column"]],
                ["id"],
                **{
                    key: foreign_key["options"][key]
                    for key in ("ondelete", "onupdate", "deferrable", "initially", "match")
                    if foreign_key.get("options", {}).get(key) is not None
                },
            )


def downgrade() -> None:
    inspector = inspect(op.get_bind())
    users_columns = {column["name"] for column in inspector.get_columns("users")}
    if "legacy_id" not in users_columns:
        return

    if op.get_bind().execute(
        sa.text("SELECT 1 FROM users WHERE legacy_id IS NULL LIMIT 1")
    ).first():
        raise RuntimeError(
            "Cannot restore integer user IDs after new users were created; "
            "legacy_id is missing for at least one user"
        )

    references = []
    for table in inspector.get_table_names():
        if table == "users":
            continue
        columns = {column["name"]: column for column in inspector.get_columns(table)}
        if "user_id_legacy" not in columns:
            if any(
                foreign_key["referred_table"] == "users"
                and foreign_key["referred_columns"] == ["id"]
                for foreign_key in inspector.get_foreign_keys(table)
            ):
                raise RuntimeError(
                    f"Cannot restore integer user IDs: {table}.user_id_legacy is missing"
                )
            continue

        if op.get_bind().execute(
            sa.text(
                f"SELECT 1 FROM {_quote(table)} "
                "WHERE user_id IS NOT NULL AND user_id_legacy IS NULL LIMIT 1"
            )
        ).first():
            raise RuntimeError(
                f"Cannot restore integer user IDs: {table} has new user references"
            )

        foreign_keys = [
            foreign_key
            for foreign_key in inspector.get_foreign_keys(table)
            if foreign_key["referred_table"] == "users"
            and foreign_key["referred_columns"] == ["id"]
        ]
        references.append(
            {
                "table": table,
                "nullable": columns["user_id"]["nullable"],
                "primary_key": inspector.get_pk_constraint(table),
                "foreign_keys": foreign_keys,
                "indexes": [
                    index
                    for index in inspector.get_indexes(table)
                    if index.get("column_names") == ["user_id"]
                    and not index.get("duplicates_constraint")
                ],
            }
        )

    primary_keys = {}
    for reference in references:
        if "user_id" in reference["primary_key"]["constrained_columns"]:
            primary_keys[reference["table"]] = reference["primary_key"]
    for table, primary_key in primary_keys.items():
        if not primary_key["name"]:
            raise RuntimeError(f"Cannot restore unnamed primary key on {table}")
        op.drop_constraint(primary_key["name"], table, type_="primary")

    for reference in references:
        table = reference["table"]
        for foreign_key in reference["foreign_keys"]:
            op.drop_constraint(foreign_key["name"], table, type_="foreignkey")
        for index in reference["indexes"]:
            op.drop_index(index["name"], table_name=table)
        op.drop_column(table, "user_id")
        op.alter_column(table, "user_id_legacy", new_column_name="user_id")
        op.alter_column(table, "user_id", nullable=reference["nullable"])
        for index in reference["indexes"]:
            op.create_index(
                index["name"],
                table,
                ["user_id"],
                unique=index["unique"],
                **index.get("dialect_options", {}),
            )

    for table, primary_key in primary_keys.items():
        op.create_primary_key(
            primary_key["name"],
            table,
            primary_key["constrained_columns"],
        )

    primary_key = inspector.get_pk_constraint("users")
    if primary_key["name"]:
        op.drop_constraint(primary_key["name"], "users", type_="primary")
    op.drop_constraint("uq_users_legacy_id", "users", type_="unique")
    op.drop_column("users", "id")
    op.alter_column("users", "legacy_id", new_column_name="id", nullable=False)
    op.create_primary_key("users_pkey", "users", ["id"])

    for reference in references:
        for foreign_key in reference["foreign_keys"]:
            op.create_foreign_key(
                foreign_key["name"],
                reference["table"],
                "users",
                foreign_key["constrained_columns"],
                foreign_key["referred_columns"],
                **{
                    key: foreign_key["options"][key]
                    for key in ("ondelete", "onupdate", "deferrable", "initially", "match")
                    if foreign_key.get("options", {}).get(key) is not None
                },
            )

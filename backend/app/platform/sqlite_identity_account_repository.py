"""SQLite persistence for INVARIUS identities and accounts.

The adapter exposes separate IdentityRepository and AccountRepository
facades over one shared SQLite database engine.

Identity and account repositories deliberately have separate public
interfaces because both protocols define create() and get() with
different meanings.

The shared engine owns the connection, schema, locking, and transaction
boundaries. Account transitions and their lifecycle events are committed
atomically.

This adapter does not authenticate principals or authorize operations.
"""

from __future__ import annotations

import math
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import TypeGuard
from uuid import UUID

from backend.app.accounts.events import AccountLifecycleEvent
from backend.app.accounts.models import Account, AccountStatus
from backend.app.accounts.repository import AccountRepository
from backend.app.core.errors import ValidationError
from backend.app.identity.models import Identity, IdentityType
from backend.app.identity.repository import IdentityRepository
from backend.app.platform.storage import (
    StorageBackendError,
    StorageConflictError,
    StorageError,
)

_SCHEMA_VERSION = 2
_TIMEOUT_DEFAULT_SECONDS = 5.0

_METADATA_TABLE = "invarius_identity_account_schema"
_IDENTITY_TABLE = "invarius_identities"
_ACCOUNT_TABLE = "invarius_accounts"
_EVENT_TABLE = "invarius_account_lifecycle_events"
_CREDENTIAL_TABLE = "invarius_credentials"
_CREDENTIAL_EVENT_TABLE = "invarius_credential_lifecycle_events"


def _is_unique_index_set(value: object) -> TypeGuard[set[tuple[str, ...]]]:
    """Validate the expected schema-index representation."""
    return isinstance(value, set) and all(
        isinstance(index, tuple)
        and bool(index)
        and all(isinstance(column, str) and column for column in index)
        for index in value
    )


_ALLOWED_TRANSITIONS = {
    AccountStatus.PENDING_VERIFICATION: {
        AccountStatus.ACTIVE,
        AccountStatus.SUSPENDED,
        AccountStatus.DEACTIVATED,
    },
    AccountStatus.ACTIVE: {
        AccountStatus.RESTRICTED,
        AccountStatus.SUSPENDED,
        AccountStatus.DEACTIVATED,
    },
    AccountStatus.RESTRICTED: {
        AccountStatus.ACTIVE,
        AccountStatus.SUSPENDED,
        AccountStatus.DEACTIVATED,
    },
    AccountStatus.SUSPENDED: {
        AccountStatus.ACTIVE,
        AccountStatus.RESTRICTED,
        AccountStatus.DEACTIVATED,
    },
    AccountStatus.DEACTIVATED: {
        AccountStatus.ACTIVE,
    },
}

_METADATA_DDL = """
CREATE TABLE invarius_identity_account_schema (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    schema_version INTEGER NOT NULL CHECK (schema_version >= 1)
)
"""

_IDENTITY_DDL = """
CREATE TABLE invarius_identities (
    identity_id TEXT PRIMARY KEY NOT NULL,
    identity_type TEXT NOT NULL
        CHECK (identity_type IN ('human', 'service', 'api_client')),
    created_at TEXT NOT NULL,
    provenance TEXT NOT NULL
        CHECK (length(trim(provenance)) BETWEEN 1 AND 128),
    version INTEGER NOT NULL CHECK (version >= 1)
)
"""

_ACCOUNT_DDL = """
CREATE TABLE invarius_accounts (
    account_id TEXT PRIMARY KEY NOT NULL,
    identity_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (
        status IN (
            'pending_verification',
            'active',
            'restricted',
            'suspended',
            'deactivated'
        )
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    provenance TEXT NOT NULL
        CHECK (length(trim(provenance)) BETWEEN 1 AND 128),
    status_reason TEXT,
    deactivated_at TEXT,

    UNIQUE (account_id, identity_id),

    FOREIGN KEY (identity_id)
        REFERENCES invarius_identities(identity_id)
        ON UPDATE RESTRICT
        ON DELETE RESTRICT,

    CHECK (
        status_reason IS NULL
        OR length(trim(status_reason)) BETWEEN 1 AND 512
    ),

    CHECK (
        (
            status IN ('pending_verification', 'active')
            AND status_reason IS NULL
        )
        OR
        (
            status IN ('restricted', 'suspended', 'deactivated')
            AND status_reason IS NOT NULL
        )
    ),

    CHECK (
        (
            status = 'deactivated'
            AND deactivated_at IS NOT NULL
        )
        OR
        (
            status != 'deactivated'
            AND deactivated_at IS NULL
        )
    )
)
"""

_EVENT_DDL = """
CREATE TABLE invarius_account_lifecycle_events (
    event_id TEXT PRIMARY KEY NOT NULL,
    occurred_at TEXT NOT NULL,
    account_id TEXT NOT NULL,
    identity_id TEXT NOT NULL,
    initiating_principal_id TEXT NOT NULL,
    previous_status TEXT NOT NULL,
    new_status TEXT NOT NULL,
    reason TEXT,
    account_version INTEGER NOT NULL CHECK (account_version >= 1),

    UNIQUE (account_id, account_version),

    FOREIGN KEY (account_id, identity_id)
        REFERENCES invarius_accounts(account_id, identity_id)
        ON UPDATE RESTRICT
        ON DELETE RESTRICT,

    CHECK (
        previous_status IN (
            'pending_verification',
            'active',
            'restricted',
            'suspended',
            'deactivated'
        )
    ),

    CHECK (
        new_status IN (
            'pending_verification',
            'active',
            'restricted',
            'suspended',
            'deactivated'
        )
    ),

    CHECK (previous_status != new_status),

    CHECK (
        reason IS NULL
        OR length(trim(reason)) BETWEEN 1 AND 512
    ),

    CHECK (
        new_status NOT IN ('restricted', 'suspended', 'deactivated')
        OR reason IS NOT NULL
    )
)
"""


_CREDENTIAL_DDL = """
CREATE TABLE invarius_credentials (
    credential_id TEXT PRIMARY KEY NOT NULL,
    principal_id TEXT NOT NULL,
    secret_digest BLOB NOT NULL CHECK (length(secret_digest) = 32),
    created_at TEXT NOT NULL,
    expires_at TEXT,
    revoked_at TEXT,
    status TEXT NOT NULL CHECK (status IN ('active', 'revoked')),
    version INTEGER NOT NULL CHECK (version >= 1),

    CHECK (expires_at IS NULL OR expires_at > created_at),
    CHECK (revoked_at IS NULL OR revoked_at >= created_at),
    CHECK (
        (status = 'active' AND revoked_at IS NULL)
        OR
        (status = 'revoked' AND revoked_at IS NOT NULL)
    )
)
"""

_CREDENTIAL_EVENT_DDL = """
CREATE TABLE invarius_credential_lifecycle_events (
    event_id TEXT PRIMARY KEY NOT NULL,
    credential_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    event_type TEXT NOT NULL
        CHECK (event_type IN ('created', 'revoked', 'rotated')),
    credential_version INTEGER NOT NULL CHECK (credential_version >= 1),
    correlation_id TEXT,

    UNIQUE (credential_id, credential_version),

    FOREIGN KEY (credential_id)
        REFERENCES invarius_credentials(credential_id)
        ON UPDATE RESTRICT
        ON DELETE RESTRICT
)
"""

_CREDENTIAL_TRIGGER_DDLS = (
    """
    CREATE TRIGGER invarius_credential_immutable_fields
    BEFORE UPDATE ON invarius_credentials
    WHEN
        NEW.credential_id != OLD.credential_id
        OR NEW.principal_id != OLD.principal_id
        OR NEW.secret_digest != OLD.secret_digest
        OR NEW.created_at != OLD.created_at
        OR NEW.expires_at IS NOT OLD.expires_at
    BEGIN
        SELECT RAISE(ABORT, 'credential identity and secret are immutable');
    END
    """,
    """
    CREATE TRIGGER invarius_credential_version_guard
    BEFORE UPDATE ON invarius_credentials
    WHEN
        NEW.version != OLD.version + 1
        OR OLD.status != 'active'
        OR NEW.status != 'revoked'
        OR NEW.revoked_at IS NULL
    BEGIN
        SELECT RAISE(ABORT, 'invalid credential lifecycle transition');
    END
    """,
    """
    CREATE TRIGGER invarius_credential_no_delete
    BEFORE DELETE ON invarius_credentials
    BEGIN
        SELECT RAISE(ABORT, 'credentials cannot be deleted');
    END
    """,
    """
    CREATE TRIGGER invarius_credential_event_matches_record
    BEFORE INSERT ON invarius_credential_lifecycle_events
    WHEN NOT EXISTS (
        SELECT 1
        FROM invarius_credentials
        WHERE credential_id = NEW.credential_id
          AND principal_id = NEW.principal_id
          AND version = NEW.credential_version
          AND (
              (NEW.event_type = 'created'
                  AND NEW.credential_version = 1
                  AND status = 'active')
              OR
              (NEW.event_type IN ('revoked', 'rotated')
                  AND status = 'revoked'
                  AND revoked_at = NEW.occurred_at)
          )
    )
    BEGIN
        SELECT RAISE(ABORT, 'credential event does not match credential state');
    END
    """,
    """
    CREATE TRIGGER invarius_credential_event_no_update
    BEFORE UPDATE ON invarius_credential_lifecycle_events
    BEGIN
        SELECT RAISE(ABORT, 'credential lifecycle events are append-only');
    END
    """,
    """
    CREATE TRIGGER invarius_credential_event_no_delete
    BEFORE DELETE ON invarius_credential_lifecycle_events
    BEGIN
        SELECT RAISE(ABORT, 'credential lifecycle events cannot be deleted');
    END
    """,
)

_TRIGGER_DDLS = (
    """
    CREATE TRIGGER invarius_identity_no_update
    BEFORE UPDATE ON invarius_identities
    BEGIN
        SELECT RAISE(ABORT, 'identity records are immutable');
    END
    """,
    """
    CREATE TRIGGER invarius_identity_no_delete
    BEFORE DELETE ON invarius_identities
    BEGIN
        SELECT RAISE(ABORT, 'identity records cannot be deleted');
    END
    """,
    """
    CREATE TRIGGER invarius_account_owner_human
    BEFORE INSERT ON invarius_accounts
    WHEN (
        SELECT identity_type
        FROM invarius_identities
        WHERE identity_id = NEW.identity_id
    ) IS NOT 'human'
    BEGIN
        SELECT RAISE(ABORT, 'only human identities may own accounts');
    END
    """,
    """
    CREATE TRIGGER invarius_account_immutable_fields
    BEFORE UPDATE ON invarius_accounts
    WHEN
        NEW.account_id != OLD.account_id
        OR NEW.identity_id != OLD.identity_id
        OR NEW.created_at != OLD.created_at
        OR NEW.provenance != OLD.provenance
    BEGIN
        SELECT RAISE(ABORT, 'account ownership and origin are immutable');
    END
    """,
    """
    CREATE TRIGGER invarius_account_no_delete
    BEFORE DELETE ON invarius_accounts
    BEGIN
        SELECT RAISE(ABORT, 'accounts cannot be deleted');
    END
    """,
    """
    CREATE TRIGGER invarius_account_version_guard
    BEFORE UPDATE ON invarius_accounts
    WHEN
        NEW.version != OLD.version + 1
        OR NEW.updated_at < OLD.updated_at
        OR NEW.status = OLD.status
        OR NOT (
            (OLD.status = 'pending_verification'
                AND NEW.status IN ('active', 'suspended', 'deactivated'))
            OR
            (OLD.status = 'active'
                AND NEW.status IN ('restricted', 'suspended', 'deactivated'))
            OR
            (OLD.status = 'restricted'
                AND NEW.status IN ('active', 'suspended', 'deactivated'))
            OR
            (OLD.status = 'suspended'
                AND NEW.status IN ('active', 'restricted', 'deactivated'))
            OR
            (OLD.status = 'deactivated'
                AND NEW.status = 'active')
        )
    BEGIN
        SELECT RAISE(ABORT, 'invalid account version or transition');
    END
    """,
    """
    CREATE TRIGGER invarius_event_matches_account
    BEFORE INSERT ON invarius_account_lifecycle_events
    WHEN NOT EXISTS (
        SELECT 1
        FROM invarius_accounts
        WHERE account_id = NEW.account_id
          AND identity_id = NEW.identity_id
          AND status = NEW.new_status
          AND version = NEW.account_version
          AND updated_at = NEW.occurred_at
          AND (
              NEW.new_status NOT IN (
                  'restricted',
                  'suspended',
                  'deactivated'
              )
              OR status_reason = NEW.reason
          )
          AND (
              (
                  NEW.account_version = 2
                  AND NEW.previous_status = 'pending_verification'
              )
              OR
              (
                  NEW.account_version > 2
                  AND EXISTS (
                      SELECT 1
                      FROM invarius_account_lifecycle_events previous_event
                      WHERE previous_event.account_id = NEW.account_id
                        AND previous_event.account_version =
                            NEW.account_version - 1
                        AND previous_event.new_status = NEW.previous_status
                  )
              )
          )
    )
    BEGIN
        SELECT RAISE(ABORT, 'lifecycle event does not match account history');
    END
    """,
    """
    CREATE TRIGGER invarius_event_no_update
    BEFORE UPDATE ON invarius_account_lifecycle_events
    BEGIN
        SELECT RAISE(ABORT, 'lifecycle events are append-only');
    END
    """,
    """
    CREATE TRIGGER invarius_event_no_delete
    BEFORE DELETE ON invarius_account_lifecycle_events
    BEGIN
        SELECT RAISE(ABORT, 'lifecycle events cannot be deleted');
    END
    """,
)


def _normalize_sql(sql: str) -> str:
    """Collapse SQL whitespace without changing token or quoted content."""
    normalized: list[str] = []
    quote: str | None = None
    pending_space = False
    index = 0

    while index < len(sql):
        character = sql[index]

        if quote is not None:
            if pending_space and normalized:
                normalized.append(" ")
            pending_space = False
            normalized.append(character)

            if quote == "]":
                if character == "]":
                    quote = None
            elif character == quote:
                if index + 1 < len(sql) and sql[index + 1] == quote:
                    normalized.append(sql[index + 1])
                    index += 1
                else:
                    quote = None

        elif character.isspace():
            pending_space = True
        else:
            if pending_space and normalized:
                normalized.append(" ")
            pending_space = False

            if character in {"'", '"', "`"}:
                quote = character
            elif character == "[":
                quote = "]"

            normalized.append(character.casefold())

        index += 1

    return "".join(normalized).strip().rstrip(";")


class _SQLiteIdentityAccountDatabase:
    """Shared connection and transaction engine for identity/account data."""

    def __init__(
        self,
        database_path: str | Path,
        *,
        timeout_seconds: float = _TIMEOUT_DEFAULT_SECONDS,
    ) -> None:
        if not isinstance(database_path, (str, Path)):
            raise ValidationError("Database path must be a string or Path.")

        path_text = str(database_path).strip()

        if not path_text or path_text == ":memory:":
            raise ValidationError(
                "Identity/account persistence requires a file-backed database path."
            )

        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValidationError("Database timeout must be a positive finite number.")

        try:
            path = Path(path_text).expanduser().resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValidationError("Database path is invalid.") from exc

        if not path.parent.is_dir():
            raise StorageBackendError(
                "The identity/account database parent directory does not exist."
            )

        self.path = path
        self.lock = RLock()
        self.closed = False
        self.connection: sqlite3.Connection | None = None

        try:
            connection = sqlite3.connect(
                str(path),
                timeout=float(timeout_seconds),
                isolation_level=None,
                check_same_thread=False,
            )
            self.connection = connection
            connection.row_factory = sqlite3.Row

            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(f"PRAGMA busy_timeout = {int(float(timeout_seconds) * 1000)}")

            if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise StorageBackendError("SQLite foreign-key enforcement could not be enabled.")

            self._initialize_schema(connection)
            self._validate_schema(connection)

            journal_mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]

            if str(journal_mode).lower() != "wal":
                raise StorageBackendError("SQLite could not enable WAL journal mode.")

            connection.execute("PRAGMA synchronous = FULL")

        except StorageError:
            self.close_after_initialization_failure()
            raise
        except sqlite3.Error as exc:
            self.close_after_initialization_failure()
            raise StorageBackendError(
                "The identity/account database could not be initialized."
            ) from exc
        except Exception:
            self.close_after_initialization_failure()
            raise

    @staticmethod
    def _initialize_schema(connection: sqlite3.Connection) -> None:
        """Create a fresh v2 schema or safely migrate a validated v1 schema."""
        core_tables = {
            _IDENTITY_TABLE,
            _ACCOUNT_TABLE,
            _EVENT_TABLE,
        }
        credential_tables = {
            _CREDENTIAL_TABLE,
            _CREDENTIAL_EVENT_TABLE,
        }
        all_domain_tables = core_tables | credential_tables

        connection.execute("BEGIN IMMEDIATE")

        try:
            existing_tables = {
                row["name"]
                for row in connection.execute(
                    """
                    SELECT name
                    FROM sqlite_master
                    WHERE type = 'table'
                    """
                ).fetchall()
            }

            metadata_exists = _METADATA_TABLE in existing_tables
            existing_domain_tables = all_domain_tables.intersection(existing_tables)

            if not metadata_exists:
                if existing_domain_tables:
                    raise StorageBackendError(
                        "Identity/account tables exist without schema metadata."
                    )

                connection.execute(_METADATA_DDL)
                connection.execute(_IDENTITY_DDL)
                connection.execute(_ACCOUNT_DDL)
                connection.execute(_EVENT_DDL)

                for trigger_ddl in _TRIGGER_DDLS:
                    connection.execute(trigger_ddl)

                connection.execute(_CREDENTIAL_DDL)
                connection.execute(_CREDENTIAL_EVENT_DDL)

                for trigger_ddl in _CREDENTIAL_TRIGGER_DDLS:
                    connection.execute(trigger_ddl)

                connection.execute(
                    f"""
                    INSERT INTO {_METADATA_TABLE} (
                        singleton_id,
                        schema_version
                    ) VALUES (1, ?)
                    """,
                    (_SCHEMA_VERSION,),
                )

            else:
                if not core_tables.issubset(existing_domain_tables):
                    raise StorageBackendError(
                        "The identity/account schema is incomplete; automatic repair is refused."
                    )

                metadata_rows = connection.execute(
                    f"""
                    SELECT schema_version
                    FROM {_METADATA_TABLE}
                    WHERE singleton_id = 1
                    """
                ).fetchall()

                if len(metadata_rows) != 1:
                    raise StorageBackendError(
                        "The identity/account schema metadata is missing or unsupported."
                    )

                schema_version = metadata_rows[0]["schema_version"]

                if schema_version == 1:
                    if credential_tables.intersection(existing_tables):
                        raise StorageBackendError(
                            "The v1 schema contains unexpected credential tables."
                        )

                    # Validate the complete old schema before changing it.
                    _SQLiteIdentityAccountDatabase._validate_schema(
                        connection,
                        expected_schema_version=1,
                        include_credentials=False,
                    )

                    # DDL and metadata update are part of this transaction.
                    connection.execute(_CREDENTIAL_DDL)
                    connection.execute(_CREDENTIAL_EVENT_DDL)

                    for trigger_ddl in _CREDENTIAL_TRIGGER_DDLS:
                        connection.execute(trigger_ddl)

                    connection.execute(
                        f"""
                        UPDATE {_METADATA_TABLE}
                        SET schema_version = ?
                        WHERE singleton_id = 1
                        """,
                        (_SCHEMA_VERSION,),
                    )

                elif schema_version == _SCHEMA_VERSION:
                    if existing_domain_tables != all_domain_tables:
                        raise StorageBackendError(
                            "The v2 identity/account schema is incomplete; "
                            "automatic repair is refused."
                        )
                else:
                    raise StorageBackendError(
                        "The identity/account schema metadata is missing or unsupported."
                    )

            connection.execute("COMMIT")

        except StorageError:
            _SQLiteIdentityAccountDatabase.rollback_safely(connection)
            raise
        except sqlite3.Error as exc:
            _SQLiteIdentityAccountDatabase.rollback_safely(connection)
            raise StorageBackendError(
                "The identity/account schema could not be initialized."
            ) from exc
        except Exception:
            _SQLiteIdentityAccountDatabase.rollback_safely(connection)
            raise

    @staticmethod
    def _validate_schema(
        connection: sqlite3.Connection,
        *,
        expected_schema_version: int = _SCHEMA_VERSION,
        include_credentials: bool = True,
    ) -> None:
        """Validate schema definitions, triggers, keys, and foreign keys."""
        expected_tables = {
            _METADATA_TABLE: _METADATA_DDL,
            _IDENTITY_TABLE: _IDENTITY_DDL,
            _ACCOUNT_TABLE: _ACCOUNT_DDL,
            _EVENT_TABLE: _EVENT_DDL,
        }
        managed_tables = [
            _METADATA_TABLE,
            _IDENTITY_TABLE,
            _ACCOUNT_TABLE,
            _EVENT_TABLE,
        ]
        trigger_ddls = list(_TRIGGER_DDLS)

        expected_unique_indexes: dict[str, object] = {
            _METADATA_TABLE: set(),
            _IDENTITY_TABLE: {("identity_id",)},
            _ACCOUNT_TABLE: {
                ("account_id",),
                ("identity_id",),
                ("account_id", "identity_id"),
            },
            _EVENT_TABLE: {
                ("event_id",),
                ("account_id", "account_version"),
            },
        }

        if include_credentials:
            expected_tables.update(
                {
                    _CREDENTIAL_TABLE: _CREDENTIAL_DDL,
                    _CREDENTIAL_EVENT_TABLE: _CREDENTIAL_EVENT_DDL,
                }
            )
            managed_tables.extend([_CREDENTIAL_TABLE, _CREDENTIAL_EVENT_TABLE])
            trigger_ddls.extend(_CREDENTIAL_TRIGGER_DDLS)
            expected_unique_indexes.update(
                {
                    _CREDENTIAL_TABLE: {("credential_id",)},
                    _CREDENTIAL_EVENT_TABLE: {
                        ("event_id",),
                        ("credential_id", "credential_version"),
                    },
                }
            )

        try:
            for table_name, expected_sql in expected_tables.items():
                row = connection.execute(
                    """
                    SELECT sql
                    FROM sqlite_master
                    WHERE type = 'table' AND name = ?
                    """,
                    (table_name,),
                ).fetchone()

                if row is None or _normalize_sql(row["sql"]) != _normalize_sql(expected_sql):
                    raise StorageBackendError(
                        f"The existing {table_name} table has an incompatible definition."
                    )

            expected_trigger_names = {trigger_ddl.split()[2] for trigger_ddl in trigger_ddls}
            placeholders = ", ".join("?" for _ in managed_tables)
            actual_triggers = connection.execute(
                f"""
                SELECT name, tbl_name
                FROM sqlite_master
                WHERE type = 'trigger'
                  AND tbl_name IN ({placeholders})
                """,
                tuple(managed_tables),
            ).fetchall()

            unexpected_triggers = {
                row["name"] for row in actual_triggers if row["name"] not in expected_trigger_names
            }
            if unexpected_triggers:
                names = ", ".join(sorted(unexpected_triggers))
                raise StorageBackendError(f"Unexpected triggers exist on managed tables: {names}.")

            for trigger_ddl in trigger_ddls:
                trigger_name = trigger_ddl.split()[2]
                row = connection.execute(
                    """
                    SELECT sql
                    FROM sqlite_master
                    WHERE type = 'trigger' AND name = ?
                    """,
                    (trigger_name,),
                ).fetchone()

                if row is None or _normalize_sql(row["sql"]) != _normalize_sql(trigger_ddl):
                    raise StorageBackendError(
                        f"The trigger {trigger_name} is missing or incompatible."
                    )

            metadata = connection.execute(
                f"""
                SELECT schema_version
                FROM {_METADATA_TABLE}
                WHERE singleton_id = 1
                """
            ).fetchall()

            if len(metadata) != 1 or metadata[0]["schema_version"] != expected_schema_version:
                raise StorageBackendError("The identity/account schema metadata is invalid.")

            foreign_key_violations = connection.execute("PRAGMA foreign_key_check").fetchall()

            if foreign_key_violations:
                raise StorageBackendError(
                    "The identity/account database contains foreign-key violations."
                )

            for table_name, expected_indexes in expected_unique_indexes.items():
                if not _is_unique_index_set(expected_indexes):
                    raise StorageBackendError(
                        f"The expected unique-index definition for {table_name} is invalid."
                    )

                indexes = connection.execute(f"PRAGMA index_list({table_name})").fetchall()
                unique_index_columns: list[tuple[str, ...]] = []

                for index in indexes:
                    if not index["unique"]:
                        continue

                    quoted_index_name = '"' + index["name"].replace('"', '""') + '"'
                    columns = connection.execute(
                        f"PRAGMA index_info({quoted_index_name})"
                    ).fetchall()
                    unique_index_columns.append(tuple(row["name"] for row in columns))

                if (
                    len(unique_index_columns) != len(expected_indexes)
                    or set(unique_index_columns) != expected_indexes
                ):
                    raise StorageBackendError(
                        f"The {table_name} table has missing or unexpected unique indexes."
                    )

        except StorageError:
            raise
        except sqlite3.Error as exc:
            raise StorageBackendError(
                "The identity/account schema could not be validated."
            ) from exc

    def connection_or_raise(self) -> sqlite3.Connection:
        """Return the open connection."""
        if self.closed or self.connection is None:
            raise StorageBackendError("The identity/account database is closed.")
        return self.connection

    @staticmethod
    def rollback_safely(connection: sqlite3.Connection) -> None:
        """Roll back without hiding the original failure."""
        try:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    @staticmethod
    def translate_integrity_error(
        exc: sqlite3.IntegrityError,
    ) -> StorageError | ValidationError:
        """Translate SQLite integrity failures using extended result codes."""
        error_name = getattr(exc, "sqlite_errorname", None)
        message = str(exc).lower()

        if (
            error_name
            in {
                "SQLITE_CONSTRAINT_PRIMARYKEY",
                "SQLITE_CONSTRAINT_UNIQUE",
                "SQLITE_CONSTRAINT_ROWID",
            }
            or "unique constraint failed" in message
            or "primary key" in message
        ):
            return StorageConflictError(
                "The identity, account, or lifecycle event already exists or conflicts."
            )

        if error_name == "SQLITE_CONSTRAINT_FOREIGNKEY" or (
            "foreign key constraint failed" in message
        ):
            return ValidationError(
                "The referenced identity or account does not exist or is inconsistent."
            )

        if (
            error_name
            in {
                "SQLITE_CONSTRAINT_CHECK",
                "SQLITE_CONSTRAINT_TRIGGER",
                "SQLITE_CONSTRAINT_NOTNULL",
            }
            or "check constraint failed" in message
            or "trigger" in message
        ):
            return ValidationError("The operation violates a domain integrity rule.")

        return StorageBackendError("SQLite rejected an identity/account integrity operation.")

    @staticmethod
    def validate_uuid(value: object, field_name: str) -> UUID:
        """Require UUID values at repository boundaries."""
        if not isinstance(value, UUID):
            raise ValidationError(f"{field_name} must be a UUID.")
        return value

    @staticmethod
    def timestamp_text(value: datetime) -> str:
        """Serialize timestamps as UTC ISO-8601 with microsecond precision."""
        if not isinstance(value, datetime):
            raise ValidationError("Timestamp must be a datetime.")

        if value.tzinfo is None or value.utcoffset() is None:
            raise ValidationError("Timestamp must be timezone-aware.")

        try:
            return value.astimezone(UTC).isoformat(timespec="microseconds")
        except (OverflowError, ValueError) as exc:
            raise ValidationError("Timestamp cannot be serialized.") from exc

    @staticmethod
    def parse_timestamp(value: str) -> datetime:
        """Parse a stored timestamp and normalize it to UTC."""
        try:
            result = datetime.fromisoformat(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise StorageBackendError("A persisted timestamp is invalid.") from exc

        if result.tzinfo is None or result.utcoffset() is None:
            raise StorageBackendError("A persisted timestamp is missing timezone information.")

        return result.astimezone(UTC)

    @staticmethod
    def identity_from_row(row: sqlite3.Row) -> Identity:
        """Reconstruct an identity from a database row."""
        try:
            return Identity(
                identity_id=UUID(row["identity_id"]),
                identity_type=IdentityType(row["identity_type"]),
                created_at=_SQLiteIdentityAccountDatabase.parse_timestamp(row["created_at"]),
                provenance=row["provenance"],
                version=row["version"],
            )
        except ValidationError as exc:
            raise StorageBackendError("A persisted identity failed domain validation.") from exc
        except StorageError:
            raise
        except (TypeError, ValueError, KeyError, OverflowError) as exc:
            raise StorageBackendError("A persisted identity failed domain validation.") from exc

    @staticmethod
    def account_from_row(row: sqlite3.Row) -> Account:
        """Reconstruct an account from a database row."""
        try:
            return Account(
                identity_id=UUID(row["identity_id"]),
                account_id=UUID(row["account_id"]),
                status=AccountStatus(row["status"]),
                created_at=_SQLiteIdentityAccountDatabase.parse_timestamp(row["created_at"]),
                updated_at=_SQLiteIdentityAccountDatabase.parse_timestamp(row["updated_at"]),
                version=row["version"],
                provenance=row["provenance"],
                status_reason=row["status_reason"],
                deactivated_at=(
                    _SQLiteIdentityAccountDatabase.parse_timestamp(row["deactivated_at"])
                    if row["deactivated_at"] is not None
                    else None
                ),
            )
        except ValidationError as exc:
            raise StorageBackendError("A persisted account failed domain validation.") from exc
        except StorageError:
            raise
        except (TypeError, ValueError, KeyError, OverflowError) as exc:
            raise StorageBackendError("A persisted account failed domain validation.") from exc

    @staticmethod
    def event_from_row(row: sqlite3.Row) -> AccountLifecycleEvent:
        """Reconstruct a lifecycle event from a database row."""
        try:
            return AccountLifecycleEvent(
                event_id=UUID(row["event_id"]),
                occurred_at=_SQLiteIdentityAccountDatabase.parse_timestamp(row["occurred_at"]),
                account_id=UUID(row["account_id"]),
                identity_id=UUID(row["identity_id"]),
                initiating_principal_id=UUID(row["initiating_principal_id"]),
                previous_status=AccountStatus(row["previous_status"]),
                new_status=AccountStatus(row["new_status"]),
                reason=row["reason"],
                account_version=row["account_version"],
            )
        except ValidationError as exc:
            raise StorageBackendError(
                "A persisted lifecycle event failed domain validation."
            ) from exc
        except StorageError:
            raise
        except (TypeError, ValueError, KeyError, OverflowError) as exc:
            raise StorageBackendError(
                "A persisted lifecycle event failed domain validation."
            ) from exc

    def close_after_initialization_failure(self) -> None:
        """Close a partially initialized connection."""
        if self.connection is not None:
            try:
                self.connection.close()
            except sqlite3.Error:
                pass

        self.connection = None
        self.closed = True

    def close(self) -> None:
        """Close the shared connection; repeated calls are safe."""
        with self.lock:
            if self.closed:
                return

            connection = self.connection
            self.closed = True
            self.connection = None

            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error as exc:
                    raise StorageBackendError(
                        "The identity/account connection could not be closed cleanly."
                    ) from exc


class SQLiteIdentityRepository(IdentityRepository):
    """IdentityRepository façade over the shared SQLite database."""

    def __init__(self, database: _SQLiteIdentityAccountDatabase) -> None:
        self._database = database

    def create(self, identity: Identity) -> Identity:
        """Persist a new identity without overwriting an existing identity."""
        if not isinstance(identity, Identity):
            raise ValidationError("identity must be an Identity instance.")

        database = self._database

        with database.lock:
            connection = database.connection_or_raise()

            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    f"""
                    INSERT INTO {_IDENTITY_TABLE} (
                        identity_id,
                        identity_type,
                        created_at,
                        provenance,
                        version
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        str(identity.identity_id),
                        identity.identity_type.value,
                        database.timestamp_text(identity.created_at),
                        identity.provenance,
                        identity.version,
                    ),
                )
                connection.execute("COMMIT")
                return identity

            except sqlite3.IntegrityError as exc:
                database.rollback_safely(connection)
                raise database.translate_integrity_error(exc) from exc
            except StorageError:
                database.rollback_safely(connection)
                raise
            except sqlite3.Error as exc:
                database.rollback_safely(connection)
                raise StorageBackendError("The identity could not be persisted.") from exc
            except Exception:
                database.rollback_safely(connection)
                raise

    def get(self, identity_id: UUID) -> Identity | None:
        """Retrieve an identity by its stable identifier."""
        normalized_id = self._database.validate_uuid(identity_id, "identity_id")

        database = self._database

        with database.lock:
            connection = database.connection_or_raise()

            try:
                row = connection.execute(
                    f"""
                    SELECT identity_id, identity_type, created_at,
                           provenance, version
                    FROM {_IDENTITY_TABLE}
                    WHERE identity_id = ?
                    """,
                    (str(normalized_id),),
                ).fetchone()
            except sqlite3.Error as exc:
                raise StorageBackendError("The identity read operation failed.") from exc

            if row is None:
                return None

            return database.identity_from_row(row)


class SQLiteAccountRepository(AccountRepository):
    """AccountRepository façade over the shared SQLite database."""

    def __init__(self, database: _SQLiteIdentityAccountDatabase) -> None:
        self._database = database

    def create(self, account: Account) -> Account:
        """Create an account for an existing HUMAN identity."""
        if not isinstance(account, Account):
            raise ValidationError("account must be an Account instance.")

        if (
            account.version != 1
            or account.status != AccountStatus.PENDING_VERIFICATION
            or account.status_reason is not None
            or account.deactivated_at is not None
        ):
            raise ValidationError("New accounts must begin at version 1 in pending verification.")

        if account.created_at != account.updated_at:
            raise ValidationError(
                "A new account must have matching creation and update timestamps."
            )

        database = self._database

        with database.lock:
            connection = database.connection_or_raise()

            try:
                connection.execute("BEGIN IMMEDIATE")

                identity_row = connection.execute(
                    f"""
                    SELECT identity_type
                    FROM {_IDENTITY_TABLE}
                    WHERE identity_id = ?
                    """,
                    (str(account.identity_id),),
                ).fetchone()

                if identity_row is None:
                    raise ValidationError("The account's owning identity does not exist.")

                if identity_row["identity_type"] != IdentityType.HUMAN.value:
                    raise ValidationError("Only HUMAN identities may own user-facing accounts.")

                connection.execute(
                    f"""
                    INSERT INTO {_ACCOUNT_TABLE} (
                        account_id,
                        identity_id,
                        status,
                        created_at,
                        updated_at,
                        version,
                        provenance,
                        status_reason,
                        deactivated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(account.account_id),
                        str(account.identity_id),
                        account.status.value,
                        database.timestamp_text(account.created_at),
                        database.timestamp_text(account.updated_at),
                        account.version,
                        account.provenance,
                        account.status_reason,
                        (
                            database.timestamp_text(account.deactivated_at)
                            if account.deactivated_at is not None
                            else None
                        ),
                    ),
                )

                connection.execute("COMMIT")
                return account

            except sqlite3.IntegrityError as exc:
                database.rollback_safely(connection)
                raise database.translate_integrity_error(exc) from exc
            except StorageError:
                database.rollback_safely(connection)
                raise
            except sqlite3.Error as exc:
                database.rollback_safely(connection)
                raise StorageBackendError("The account could not be persisted.") from exc
            except Exception:
                database.rollback_safely(connection)
                raise

    def get(self, account_id: UUID) -> Account | None:
        """Retrieve an account by its stable identifier."""
        normalized_id = self._database.validate_uuid(account_id, "account_id")

        database = self._database

        with database.lock:
            connection = database.connection_or_raise()

            try:
                row = connection.execute(
                    f"""
                    SELECT account_id, identity_id, status, created_at,
                           updated_at, version, provenance, status_reason,
                           deactivated_at
                    FROM {_ACCOUNT_TABLE}
                    WHERE account_id = ?
                    """,
                    (str(normalized_id),),
                ).fetchone()
            except sqlite3.Error as exc:
                raise StorageBackendError("The account read operation failed.") from exc

            if row is None:
                return None

            return database.account_from_row(row)

    def get_by_identity(self, identity_id: UUID) -> Account | None:
        """Retrieve the account owned by an identity, if it exists."""
        normalized_id = self._database.validate_uuid(identity_id, "identity_id")

        database = self._database

        with database.lock:
            connection = database.connection_or_raise()

            try:
                row = connection.execute(
                    f"""
                    SELECT account_id, identity_id, status, created_at,
                           updated_at, version, provenance, status_reason,
                           deactivated_at
                    FROM {_ACCOUNT_TABLE}
                    WHERE identity_id = ?
                    """,
                    (str(normalized_id),),
                ).fetchone()
            except sqlite3.Error as exc:
                raise StorageBackendError("The account-by-identity read operation failed.") from exc

            if row is None:
                return None

            return database.account_from_row(row)

    def transition(
        self,
        account: Account,
        event: AccountLifecycleEvent,
        *,
        expected_version: int,
    ) -> Account:
        """Commit an account transition and its event atomically."""
        if not isinstance(account, Account):
            raise ValidationError("account must be an Account instance.")

        if not isinstance(event, AccountLifecycleEvent):
            raise ValidationError("event must be an AccountLifecycleEvent instance.")

        if (
            isinstance(expected_version, bool)
            or not isinstance(expected_version, int)
            or expected_version < 1
        ):
            raise ValidationError("expected_version must be a positive integer.")

        if account.version != expected_version + 1:
            raise ValidationError(
                "The candidate account version must be exactly one greater than expected_version."
            )

        if account.updated_at != event.occurred_at:
            raise ValidationError("The account update timestamp must match the event timestamp.")

        if (
            event.account_id != account.account_id
            or event.identity_id != account.identity_id
            or event.new_status != account.status
            or event.account_version != account.version
        ):
            raise ValidationError("The lifecycle event does not match the candidate account.")

        if (
            account.status
            in {
                AccountStatus.RESTRICTED,
                AccountStatus.SUSPENDED,
                AccountStatus.DEACTIVATED,
            }
            and event.reason != account.status_reason
        ):
            raise ValidationError(
                "The lifecycle event reason must match the account status reason."
            )

        database = self._database

        with database.lock:
            connection = database.connection_or_raise()

            try:
                connection.execute("BEGIN IMMEDIATE")

                current_row = connection.execute(
                    f"""
                    SELECT account_id, identity_id, status, created_at,
                           updated_at, version, provenance, status_reason,
                           deactivated_at
                    FROM {_ACCOUNT_TABLE}
                    WHERE account_id = ?
                    """,
                    (str(account.account_id),),
                ).fetchone()

                if current_row is None:
                    raise StorageConflictError("The account no longer exists.")

                current = database.account_from_row(current_row)

                if current.version != expected_version:
                    raise StorageConflictError(
                        "The account version does not match expected_version."
                    )

                if (
                    current.identity_id != account.identity_id
                    or current.account_id != account.account_id
                    or current.created_at != account.created_at
                    or current.provenance != account.provenance
                ):
                    raise ValidationError("An account transition cannot change immutable fields.")

                if event.previous_status != current.status:
                    raise ValidationError(
                        "The event previous status does not match the stored account."
                    )

                if account.status == current.status:
                    raise ValidationError(
                        "A lifecycle event must represent an actual state change."
                    )

                if account.status not in _ALLOWED_TRANSITIONS[current.status]:
                    raise ValidationError(
                        "The requested account status transition is not permitted."
                    )

                current_updated_at = current.updated_at
                if current_updated_at is None:
                    raise StorageBackendError(
                        "A persisted account is missing its update timestamp."
                    )

                if account.updated_at < current_updated_at:
                    raise ValidationError("An account transition timestamp cannot move backwards.")

                cursor = connection.execute(
                    f"""
                    UPDATE {_ACCOUNT_TABLE}
                    SET status = ?,
                        updated_at = ?,
                        version = ?,
                        status_reason = ?,
                        deactivated_at = ?
                    WHERE account_id = ?
                      AND identity_id = ?
                      AND version = ?
                    """,
                    (
                        account.status.value,
                        database.timestamp_text(account.updated_at),
                        account.version,
                        account.status_reason,
                        (
                            database.timestamp_text(account.deactivated_at)
                            if account.deactivated_at is not None
                            else None
                        ),
                        str(account.account_id),
                        str(account.identity_id),
                        expected_version,
                    ),
                )

                if cursor.rowcount != 1:
                    raise StorageConflictError("The account changed during the transition.")

                connection.execute(
                    f"""
                    INSERT INTO {_EVENT_TABLE} (
                        event_id,
                        occurred_at,
                        account_id,
                        identity_id,
                        initiating_principal_id,
                        previous_status,
                        new_status,
                        reason,
                        account_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(event.event_id),
                        database.timestamp_text(event.occurred_at),
                        str(event.account_id),
                        str(event.identity_id),
                        str(event.initiating_principal_id),
                        event.previous_status.value,
                        event.new_status.value,
                        event.reason,
                        event.account_version,
                    ),
                )

                connection.execute("COMMIT")
                return account

            except sqlite3.IntegrityError as exc:
                database.rollback_safely(connection)
                raise database.translate_integrity_error(exc) from exc
            except StorageError:
                database.rollback_safely(connection)
                raise
            except sqlite3.Error as exc:
                database.rollback_safely(connection)
                raise StorageBackendError("The account transition could not be committed.") from exc
            except Exception:
                database.rollback_safely(connection)
                raise

    def get_lifecycle_events(
        self,
        account_id: UUID,
    ) -> tuple[AccountLifecycleEvent, ...]:
        """Retrieve lifecycle events in account-version order."""
        normalized_id = self._database.validate_uuid(account_id, "account_id")

        database = self._database

        with database.lock:
            connection = database.connection_or_raise()

            try:
                rows = connection.execute(
                    f"""
                    SELECT event_id, occurred_at, account_id, identity_id,
                           initiating_principal_id, previous_status,
                           new_status, reason, account_version
                    FROM {_EVENT_TABLE}
                    WHERE account_id = ?
                    ORDER BY account_version ASC
                    """,
                    (str(normalized_id),),
                ).fetchall()
            except sqlite3.Error as exc:
                raise StorageBackendError("The lifecycle-event read operation failed.") from exc

            return tuple(database.event_from_row(row) for row in rows)


class SQLiteIdentityAccountRepository:
    """Own and expose the shared identity and account repository façades.

    Use ``identities`` for IdentityRepository operations and ``accounts``
    for AccountRepository operations. This bundle owns the shared connection.
    """

    def __init__(
        self,
        database_path: str | Path,
        *,
        timeout_seconds: float = _TIMEOUT_DEFAULT_SECONDS,
    ) -> None:
        self._database = _SQLiteIdentityAccountDatabase(
            database_path,
            timeout_seconds=timeout_seconds,
        )
        self.identities = SQLiteIdentityRepository(self._database)
        self.accounts = SQLiteAccountRepository(self._database)

        from backend.app.platform.sqlite_credential_repository import (
            SQLiteCredentialRepository,
        )

        self.credentials = SQLiteCredentialRepository(self._database)

    def close(self) -> None:
        """Close the shared database connection."""
        self._database.close()

    def __enter__(self) -> SQLiteIdentityAccountRepository:
        """Return the repository bundle as a context manager."""
        with self._database.lock:
            self._database.connection_or_raise()
        return self

    def __exit__(
        self,
        exc_type: object,
        exc_value: object,
        traceback: object,
    ) -> None:
        """Close the shared connection when leaving the context."""
        self.close()

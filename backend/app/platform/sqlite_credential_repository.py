from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from uuid import UUID, uuid4

from backend.app.core.errors import ValidationError
from backend.app.platform.sqlite_identity_account_repository import (
    _CREDENTIAL_EVENT_TABLE,
    _CREDENTIAL_TABLE,
    _SQLiteIdentityAccountDatabase,
)
from backend.app.platform.storage import (
    StorageBackendError,
    StorageConflictError,
    StorageError,
)
from backend.app.security.credential_events import (
    CredentialEventType,
    CredentialLifecycleEvent,
)
from backend.app.security.credential_repository import CredentialRepository
from backend.app.security.credentials import Credential, CredentialStatus


class SQLiteCredentialRepository(CredentialRepository):
    """SQLite persistence for credentials and lifecycle events."""

    def __init__(self, database: _SQLiteIdentityAccountDatabase) -> None:
        self._database = database

    @staticmethod
    def _correlation_id(value: str | None) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            raise ValidationError("correlation_id must be a non-empty string.")
        return value.strip()

    def _credential_from_row(self, row: sqlite3.Row) -> Credential:
        database = self._database
        try:
            return Credential(
                credential_id=UUID(row["credential_id"]),
                principal_id=UUID(row["principal_id"]),
                secret_digest=bytes(row["secret_digest"]),
                created_at=database.parse_timestamp(row["created_at"]),
                expires_at=(
                    database.parse_timestamp(row["expires_at"])
                    if row["expires_at"] is not None
                    else None
                ),
                revoked_at=(
                    database.parse_timestamp(row["revoked_at"])
                    if row["revoked_at"] is not None
                    else None
                ),
                status=CredentialStatus(row["status"]),
                version=row["version"],
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise StorageBackendError("A stored credential record is malformed.") from exc

    def _event_from_row(self, row: sqlite3.Row) -> CredentialLifecycleEvent:
        database = self._database
        try:
            return CredentialLifecycleEvent(
                event_id=UUID(row["event_id"]),
                credential_id=UUID(row["credential_id"]),
                principal_id=UUID(row["principal_id"]),
                occurred_at=database.parse_timestamp(row["occurred_at"]),
                event_type=CredentialEventType(row["event_type"]),
                credential_version=row["credential_version"],
                correlation_id=row["correlation_id"],
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise StorageBackendError("A stored credential lifecycle event is malformed.") from exc

    def _insert_event(
        self,
        connection: sqlite3.Connection,
        credential: Credential,
        event_type: CredentialEventType,
        occurred_at: datetime,
        correlation_id: str | None,
    ) -> None:
        database = self._database
        connection.execute(
            f"""
            INSERT INTO {_CREDENTIAL_EVENT_TABLE} (
                event_id, credential_id, principal_id, occurred_at,
                event_type, credential_version, correlation_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid4()),
                str(credential.credential_id),
                str(credential.principal_id),
                database.timestamp_text(occurred_at),
                event_type.value,
                credential.version,
                correlation_id,
            ),
        )

    def create(
        self,
        credential: Credential,
        *,
        correlation_id: str | None = None,
    ) -> Credential:
        if not isinstance(credential, Credential):
            raise ValidationError("credential must be a Credential instance.")
        if credential.status is not CredentialStatus.ACTIVE:
            raise ValidationError("Only active credentials can be created.")
        if credential.version != 1:
            raise ValidationError("A new credential must have version 1.")

        correlation_id = self._correlation_id(correlation_id)
        database = self._database

        with database.lock:
            connection = database.connection_or_raise()
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    f"""
                    INSERT INTO {_CREDENTIAL_TABLE} (
                        credential_id, principal_id, secret_digest,
                        created_at, expires_at, revoked_at, status, version
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(credential.credential_id),
                        str(credential.principal_id),
                        credential.secret_digest,
                        database.timestamp_text(credential.created_at),
                        (
                            database.timestamp_text(credential.expires_at)
                            if credential.expires_at is not None
                            else None
                        ),
                        None,
                        credential.status.value,
                        credential.version,
                    ),
                )
                self._insert_event(
                    connection,
                    credential,
                    CredentialEventType.CREATED,
                    credential.created_at,
                    correlation_id,
                )
                connection.execute("COMMIT")
                return credential
            except sqlite3.IntegrityError as exc:
                database.rollback_safely(connection)
                raise database.translate_integrity_error(exc) from exc
            except (StorageError, ValidationError):
                database.rollback_safely(connection)
                raise
            except (sqlite3.Error, ValueError, TypeError) as exc:
                database.rollback_safely(connection)
                raise StorageBackendError("The credential could not be persisted.") from exc

    def get(self, credential_id: UUID) -> Credential | None:
        credential_id = self._database.validate_uuid(credential_id, "credential_id")
        database = self._database

        with database.lock:
            connection = database.connection_or_raise()
            try:
                row = connection.execute(
                    f"""
                    SELECT *
                    FROM {_CREDENTIAL_TABLE}
                    WHERE credential_id = ?
                    """,
                    (str(credential_id),),
                ).fetchone()
                return self._credential_from_row(row) if row is not None else None
            except StorageError:
                raise
            except sqlite3.Error as exc:
                raise StorageBackendError("The credential could not be retrieved.") from exc

    def revoke(
        self,
        credential_id: UUID,
        *,
        expected_version: int,
        at: datetime | None = None,
        correlation_id: str | None = None,
    ) -> Credential:
        credential_id = self._database.validate_uuid(credential_id, "credential_id")
        if (
            isinstance(expected_version, bool)
            or not isinstance(expected_version, int)
            or expected_version < 1
        ):
            raise ValidationError("expected_version must be a positive integer.")

        correlation_id = self._correlation_id(correlation_id)
        revoked_at = at if at is not None else datetime.now(UTC)
        database = self._database

        with database.lock:
            connection = database.connection_or_raise()
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    f"""
                    SELECT *
                    FROM {_CREDENTIAL_TABLE}
                    WHERE credential_id = ?
                    """,
                    (str(credential_id),),
                ).fetchone()

                if row is None:
                    raise StorageConflictError("The credential does not exist.")

                current = self._credential_from_row(row)
                if current.version != expected_version:
                    raise StorageConflictError("The credential version has changed.")
                if current.status is not CredentialStatus.ACTIVE:
                    raise StorageConflictError("The credential is already revoked.")

                revoked = Credential(
                    credential_id=current.credential_id,
                    principal_id=current.principal_id,
                    secret_digest=current.secret_digest,
                    created_at=current.created_at,
                    expires_at=current.expires_at,
                    revoked_at=revoked_at,
                    status=CredentialStatus.REVOKED,
                    version=current.version + 1,
                )

                cursor = connection.execute(
                    f"""
                    UPDATE {_CREDENTIAL_TABLE}
                    SET revoked_at = ?, status = ?, version = ?
                    WHERE credential_id = ? AND version = ? AND status = ?
                    """,
                    (
                        database.timestamp_text(revoked_at),
                        revoked.status.value,
                        revoked.version,
                        str(credential_id),
                        expected_version,
                        CredentialStatus.ACTIVE.value,
                    ),
                )
                if cursor.rowcount != 1:
                    raise StorageConflictError("The credential changed during revocation.")

                self._insert_event(
                    connection,
                    revoked,
                    CredentialEventType.REVOKED,
                    revoked_at,
                    correlation_id,
                )
                connection.execute("COMMIT")
                return revoked
            except sqlite3.IntegrityError as exc:
                database.rollback_safely(connection)
                raise database.translate_integrity_error(exc) from exc
            except (StorageError, ValidationError):
                database.rollback_safely(connection)
                raise
            except (sqlite3.Error, ValueError, TypeError) as exc:
                database.rollback_safely(connection)
                raise StorageBackendError("The credential could not be revoked.") from exc

    def get_lifecycle_events(
        self,
        credential_id: UUID,
    ) -> tuple[CredentialLifecycleEvent, ...]:
        credential_id = self._database.validate_uuid(credential_id, "credential_id")
        database = self._database

        with database.lock:
            connection = database.connection_or_raise()
            try:
                rows = connection.execute(
                    f"""
                    SELECT *
                    FROM {_CREDENTIAL_EVENT_TABLE}
                    WHERE credential_id = ?
                    ORDER BY credential_version ASC
                    """,
                    (str(credential_id),),
                ).fetchall()
                return tuple(self._event_from_row(row) for row in rows)
            except StorageError:
                raise
            except sqlite3.Error as exc:
                raise StorageBackendError(
                    "Credential lifecycle events could not be retrieved."
                ) from exc

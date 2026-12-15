"""Phase 6.2 tests for Step 6 PostgreSQL models, migration 0004, lifecycle, ledger immutability, outbox, and grants."""

import asyncio
from datetime import datetime, timedelta, timezone
import os
import uuid
from alembic import command
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import MAX_BOUND_OUTPUT_TOKENS, get_settings
from app.models import (
    InferenceRequest,
    InferenceRequestState,
    QuotaOutboxEvent,
    QuotaOutboxStatus,
    QuotaPolicy,
    QuotaPolicyScopeType,
    UsageLedgerEvent,
    UsageLedgerOutcome,
)
from app.models.quotas import calculate_billed_total_tokens, utc_quota_period
from tests.test_migrations import _alembic_config, _table_exists


def _get_test_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL must be set to run Phase 6.2 DB tests on vk_ai_test.")
    runtime_url = get_settings().database_url.get_secret_value().strip()
    assert url != runtime_url, "TEST_DATABASE_URL must be isolated from runtime DATABASE_URL."
    return url


def test_step6_migration_0004_upgrade_downgrade_and_reupgrade_on_test_db() -> None:
    """Verify 0004_quota_and_usage_ledger upgrades cleanly from 0003_api_keys, downgrades, and re-upgrades."""
    test_db_url = _get_test_db_url()
    cfg = _alembic_config(test_db_url)
    step6_tables = (
        "quota_policies",
        "inference_requests",
        "usage_ledger_events",
        "quota_outbox_events",
    )

    if asyncio.run(_table_exists(test_db_url, "quota_policies")):
        command.downgrade(cfg, "0003_api_keys")
    else:
        command.upgrade(cfg, "0003_api_keys")

    assert asyncio.run(_table_exists(test_db_url, "api_keys")) is True
    for tbl in step6_tables:
        assert asyncio.run(_table_exists(test_db_url, tbl)) is False

    command.upgrade(cfg, "head")
    for tbl in step6_tables:
        assert asyncio.run(_table_exists(test_db_url, tbl)) is True

    # Downgrade one step back to 0003_api_keys preserves Steps 1-5 tables
    command.downgrade(cfg, "0003_api_keys")
    for tbl in step6_tables:
        assert asyncio.run(_table_exists(test_db_url, tbl)) is False
    for preserved_tbl in ("infra_metadata", "users", "refresh_sessions", "auth_audit_logs", "api_keys"):
        assert asyncio.run(_table_exists(test_db_url, preserved_tbl)) is True

    # Re-upgrade cleanly to head
    command.upgrade(cfg, "head")
    for tbl in step6_tables:
        assert asyncio.run(_table_exists(test_db_url, tbl)) is True


def test_step6_models_constraints_and_indexes_on_test_db() -> None:
    """Verify schema columns, FKs, unique keys, indexes, and quota_policies invariants."""
    test_db_url = _get_test_db_url()
    command.upgrade(_alembic_config(test_db_url), "head")
    settings = get_settings()

    assert QuotaPolicy.__tablename__ == "quota_policies"
    assert InferenceRequest.__tablename__ == "inference_requests"
    assert UsageLedgerEvent.__tablename__ == "usage_ledger_events"
    assert QuotaOutboxEvent.__tablename__ == "quota_outbox_events"

    async def _run() -> None:
        engine = create_async_engine(test_db_url)
        try:
            async with engine.connect() as conn:
                async with conn.begin() as tx:
                    # Verify indexes across all 4 tables
                    idx_rows = (
                        await conn.execute(
                            text(
                                "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' "
                                "AND tablename IN ('quota_policies', 'inference_requests', 'usage_ledger_events', 'quota_outbox_events')"
                            )
                        )
                    ).scalars().all()
                    for expected_idx in (
                        "uq_quota_policies_scope_key",
                        "ix_quota_policies_scope_type",
                        "ix_quota_policies_user_id",
                        "ix_quota_policies_api_key_id",
                        "ix_quota_policies_is_enabled",
                        "uq_inference_requests_request_id",
                        "ix_inference_requests_status",
                        "ix_inference_requests_user_id",
                        "ix_inference_requests_api_key_id",
                        "ix_inference_requests_service_name",
                        "ix_inference_requests_created_at",
                        "ix_inference_requests_lease_expires_at",
                        "uq_usage_ledger_events_request_id",
                        "uq_usage_ledger_events_inference_request_id",
                        "ix_usage_ledger_events_user_period",
                        "ix_usage_ledger_events_api_key_period",
                        "ix_usage_ledger_events_service_period",
                        "ix_usage_ledger_events_model",
                        "ix_usage_ledger_events_quota_day",
                        "ix_usage_ledger_events_quota_month",
                        "ix_usage_ledger_events_created_at",
                        "uq_quota_outbox_events_event_id",
                        "uq_quota_outbox_events_req_type",
                        "ix_quota_outbox_events_status_retry",
                        "ix_quota_outbox_events_request_id",
                    ):
                        assert expected_idx in idx_rows

                    # Seed user + Tier 2 key
                    user_id = uuid.uuid4()
                    key_id = uuid.uuid4()
                    await conn.execute(
                        text(
                            "INSERT INTO users (id, email, full_name, role, password_hash) "
                            "VALUES (:uid, :email, 'Quota User', 'student', 'h')"
                        ),
                        {"uid": user_id, "email": f"q-{uuid.uuid4().hex[:8]}@vk.edu"},
                    )
                    await conn.execute(
                        text(
                            "INSERT INTO api_keys (id, key_hash, hmac_key_version, key_prefix, tier, owner_user_id, name) "
                            "VALUES (:kid, :kh, 1, 'vk-user-0123456789ab', 'tier2', :uid, 'Dev Key')"
                        ),
                        {"kid": key_id, "kh": uuid.uuid4().hex * 2, "uid": user_id},
                    )

                    # Insert valid role default matching Phase 6.1 settings
                    student_defaults = settings.role_default_quotas["student"]
                    await conn.execute(
                        text(
                            "INSERT INTO quota_policies (scope_type, scope_key, role_name, rpm_limit, tpm_limit, "
                            "daily_token_limit, monthly_token_limit, max_output_tokens) "
                            "VALUES (:stype, 'role:student', 'student', :rpm, :tpm, :daily, :monthly, :max_out)"
                        ),
                        {
                            "stype": QuotaPolicyScopeType.ROLE_DEFAULT.value,
                            "rpm": student_defaults.rpm_limit,
                            "tpm": student_defaults.tpm_limit,
                            "daily": student_defaults.daily_token_limit,
                            "monthly": student_defaults.monthly_token_limit,
                            "max_out": student_defaults.max_output_tokens,
                        },
                    )

                    # Duplicate scope_key rejected
                    with pytest.raises(IntegrityError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text(
                                    "INSERT INTO quota_policies (scope_type, scope_key, role_name, rpm_limit, tpm_limit, "
                                    "daily_token_limit, monthly_token_limit, max_output_tokens) "
                                    "VALUES ('role_default', 'role:student', 'student', 10, 1000, 10000, 20000, 512)"
                                )
                            )

                    # Valid user & api_key overrides
                    await conn.execute(
                        text(
                            "INSERT INTO quota_policies (scope_type, scope_key, user_id, rpm_limit, tpm_limit, "
                            "daily_token_limit, monthly_token_limit, max_output_tokens) "
                            "VALUES ('user_override', :skey, :uid, 25, 25000, 100000, 1000000, 1024)"
                        ),
                        {"skey": f"user:{user_id}", "uid": user_id},
                    )
                    await conn.execute(
                        text(
                            "INSERT INTO quota_policies (scope_type, scope_key, api_key_id, rpm_limit, tpm_limit, "
                            "daily_token_limit, monthly_token_limit, max_output_tokens) "
                            "VALUES ('api_key_override', :skey, :kid, 5, 5000, 20000, 200000, 512)"
                        ),
                        {"skey": f"api_key:{key_id}", "kid": key_id},
                    )

                    # Reject 0/negative limits, monthly < daily, max_output > MAX_BOUND_OUTPUT_TOKENS, bad scope target
                    for bad_sql, bad_params in (
                        (
                            "INSERT INTO quota_policies (scope_type, scope_key, rpm_limit, tpm_limit, daily_token_limit, monthly_token_limit, max_output_tokens) "
                            "VALUES ('tier1_default', 'tier:tier1', 0, 1000, 10000, 20000, 512)",
                            {},
                        ),
                        (
                            "INSERT INTO quota_policies (scope_type, scope_key, rpm_limit, tpm_limit, daily_token_limit, monthly_token_limit, max_output_tokens) "
                            "VALUES ('tier1_default', 'tier:tier1', 10, -1, 10000, 20000, 512)",
                            {},
                        ),
                        (
                            "INSERT INTO quota_policies (scope_type, scope_key, rpm_limit, tpm_limit, daily_token_limit, monthly_token_limit, max_output_tokens) "
                            "VALUES ('tier1_default', 'tier:tier1', 10, 1000, 50000, 40000, 512)",
                            {},
                        ),
                        (
                            "INSERT INTO quota_policies (scope_type, scope_key, rpm_limit, tpm_limit, daily_token_limit, monthly_token_limit, max_output_tokens) "
                            "VALUES ('tier1_default', 'tier:tier1', 10, 1000, 10000, 20000, :over_out)",
                            {"over_out": MAX_BOUND_OUTPUT_TOKENS + 1},
                        ),
                        (
                            "INSERT INTO quota_policies (scope_type, scope_key, role_name, rpm_limit, tpm_limit, daily_token_limit, monthly_token_limit, max_output_tokens) "
                            "VALUES ('tier1_default', 'tier:tier1', 'student', 10, 1000, 10000, 20000, 512)",
                            {},
                        ),
                    ):
                        with pytest.raises(IntegrityError):
                            async with conn.begin_nested():
                                await conn.execute(text(bad_sql), bad_params)

                    await tx.rollback()
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_inference_request_lifecycle_states_transitions_and_constraints_on_test_db() -> None:
    """Verify valid inference_requests lifecycle states, DB transition trigger, uniqueness, and token checks."""
    test_db_url = _get_test_db_url()
    command.upgrade(_alembic_config(test_db_url), "head")

    async def _run() -> None:
        engine = create_async_engine(test_db_url)
        try:
            async with engine.connect() as conn:
                async with conn.begin() as tx:
                    user_id = uuid.uuid4()
                    await conn.execute(
                        text(
                            "INSERT INTO users (id, email, full_name, role, password_hash) "
                            "VALUES (:uid, :email, 'Lifecycle User', 'teacher', 'h')"
                        ),
                        {"uid": user_id, "email": f"lc-{uuid.uuid4().hex[:8]}@vk.edu"},
                    )

                    req_id = f"req-{uuid.uuid4()}"
                    row_id = uuid.uuid4()
                    await conn.execute(
                        text(
                            "INSERT INTO inference_requests (id, request_id, caller_kind, auth_method, user_id, model, "
                            "status, reserved_input_tokens, reserved_output_tokens, reserved_total_tokens) "
                            "VALUES (:id, :rid, 'user', 'jwt', :uid, 'vk-campus-default', 'CREATED', 50, 256, 306)"
                        ),
                        {"id": row_id, "rid": req_id, "uid": user_id},
                    )

                    # Duplicate request_id rejected
                    with pytest.raises(IntegrityError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text(
                                    "INSERT INTO inference_requests (request_id, caller_kind, auth_method, user_id, model, status) "
                                    "VALUES (:rid, 'user', 'jwt', :uid, 'vk-campus-default', 'CREATED')"
                                ),
                                {"rid": req_id, "uid": user_id},
                            )

                    # Negative token or invalid state rejected
                    with pytest.raises(IntegrityError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text(
                                    "INSERT INTO inference_requests (request_id, caller_kind, auth_method, user_id, model, "
                                    "status, reserved_input_tokens, reserved_output_tokens, reserved_total_tokens) "
                                    "VALUES (:rid, 'user', 'jwt', :uid, 'vk-campus-default', 'CREATED', -1, 10, 9)"
                                ),
                                {"rid": f"neg-{uuid.uuid4()}", "uid": user_id},
                            )

                    with pytest.raises(IntegrityError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text(
                                    "INSERT INTO inference_requests (request_id, caller_kind, auth_method, user_id, model, status) "
                                    "VALUES (:rid, 'user', 'jwt', :uid, 'vk-campus-default', 'BOGUS_STATE')"
                                ),
                                {"rid": f"badstate-{uuid.uuid4()}", "uid": user_id},
                            )

                    # Invalid direct jump CREATED -> COMPLETED rejected by trigger
                    with pytest.raises(DBAPIError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text("UPDATE inference_requests SET status = 'COMPLETED' WHERE id = :id"),
                                {"id": row_id},
                            )

                    # Valid forward path: CREATED -> RESERVED -> INFERENCE_RUNNING -> UNKNOWN
                    await conn.execute(
                        text(
                            "UPDATE inference_requests SET status = :st, reserved_at = now() WHERE id = :id"
                        ),
                        {"id": row_id, "st": InferenceRequestState.RESERVED.value},
                    )
                    await conn.execute(
                        text(
                            "UPDATE inference_requests SET status = :st, inference_started_at = now() WHERE id = :id"
                        ),
                        {"id": row_id, "st": InferenceRequestState.INFERENCE_RUNNING.value},
                    )
                    await conn.execute(
                        text(
                            "UPDATE inference_requests SET status = :st, error_type = 'gateway_timeout' WHERE id = :id"
                        ),
                        {"id": row_id, "st": InferenceRequestState.UNKNOWN.value},
                    )

                    # UNKNOWN remains persisted & cannot revert to RESERVED
                    persisted_state = (
                        await conn.execute(
                            text("SELECT status FROM inference_requests WHERE id = :id"),
                            {"id": row_id},
                        )
                    ).scalar_one()
                    assert persisted_state == "UNKNOWN"

                    with pytest.raises(DBAPIError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text("UPDATE inference_requests SET status = 'RESERVED' WHERE id = :id"),
                                {"id": row_id},
                            )

                    # Complete second request cleanly and verify terminal lock
                    req2_id = uuid.uuid4()
                    await conn.execute(
                        text(
                            "INSERT INTO inference_requests (id, request_id, caller_kind, auth_method, user_id, model, "
                            "status, reserved_input_tokens, reserved_output_tokens, reserved_total_tokens) "
                            "VALUES (:id, :rid, 'user', 'jwt', :uid, 'vk-campus-default', 'CREATED', 20, 100, 120)"
                        ),
                        {"id": req2_id, "rid": f"req2-{uuid.uuid4()}", "uid": user_id},
                    )
                    await conn.execute(
                        text("UPDATE inference_requests SET status = 'RESERVED' WHERE id = :id"),
                        {"id": req2_id},
                    )
                    await conn.execute(
                        text("UPDATE inference_requests SET status = 'INFERENCE_RUNNING' WHERE id = :id"),
                        {"id": req2_id},
                    )
                    await conn.execute(
                        text(
                            "UPDATE inference_requests SET status = 'COMPLETED', actual_input_tokens = 18, "
                            "actual_output_tokens = 40, actual_reasoning_tokens = 15, actual_total_tokens = 58 WHERE id = :id"
                        ),
                        {"id": req2_id},
                    )
                    with pytest.raises(DBAPIError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text("UPDATE inference_requests SET status = 'FAILED' WHERE id = :id"),
                                {"id": req2_id},
                            )

                    await tx.rollback()
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_usage_ledger_accounting_and_trigger_immutability_on_test_db() -> None:
    """Verify reasoning token non-double-counting, UTC periods, uniqueness, and trigger immutability."""
    test_db_url = _get_test_db_url()
    command.upgrade(_alembic_config(test_db_url), "head")

    ts = datetime(2026, 12, 15, 23, 50, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    q_day, q_month = utc_quota_period(ts)
    assert q_day.isoformat() == "2026-12-15"
    assert q_month == "2026-12"
    assert calculate_billed_total_tokens(100, 50) == 150

    async def _run() -> None:
        engine = create_async_engine(test_db_url)
        try:
            async with engine.connect() as conn:
                async with conn.begin() as tx:
                    actor_id = uuid.uuid4()
                    t1_key_id = uuid.uuid4()
                    await conn.execute(
                        text(
                            "INSERT INTO users (id, email, full_name, role, password_hash) "
                            "VALUES (:uid, :email, 'Admin User', 'admin', 'h')"
                        ),
                        {"uid": actor_id, "email": f"adm-{uuid.uuid4().hex[:8]}@vk.edu"},
                    )
                    await conn.execute(
                        text(
                            "INSERT INTO api_keys (id, key_hash, hmac_key_version, key_prefix, tier, service_name, name, created_by_user_id) "
                            "VALUES (:kid, :kh, 1, 'vk-campus-112233445566', 'tier1', 'college-chatbot', 'Bot Key', :uid)"
                        ),
                        {"kid": t1_key_id, "kh": uuid.uuid4().hex * 2, "uid": actor_id},
                    )
                    inf_id = uuid.uuid4()
                    req_id = f"ledger-req-{uuid.uuid4()}"
                    await conn.execute(
                        text(
                            "INSERT INTO inference_requests (id, request_id, caller_kind, auth_method, api_key_id, service_name, "
                            "model, status, reserved_input_tokens, reserved_output_tokens, reserved_total_tokens) "
                            "VALUES (:id, :rid, 'service', 'api_key_tier1', :kid, 'college-chatbot', 'vk-campus-reasoning', 'CREATED', 100, 500, 600)"
                        ),
                        {"id": inf_id, "rid": req_id, "kid": t1_key_id},
                    )

                    # Double-counting reasoning tokens (100 + 50 + 20 = 170) rejected by DB check
                    with pytest.raises(IntegrityError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text(
                                    "INSERT INTO usage_ledger_events (request_id, inference_request_id, caller_kind, auth_method, "
                                    "api_key_id, service_name, model, outcome, input_tokens, output_tokens, reasoning_tokens, total_tokens, "
                                    "quota_day, quota_month) "
                                    "VALUES (:rid, :iid, 'service', 'api_key_tier1', :kid, 'college-chatbot', 'vk-campus-reasoning', "
                                    ":out, 100, 50, 20, 170, :qday, :qmonth)"
                                ),
                                {
                                    "rid": req_id,
                                    "iid": inf_id,
                                    "kid": t1_key_id,
                                    "out": UsageLedgerOutcome.COMPLETED.value,
                                    "qday": q_day,
                                    "qmonth": q_month,
                                },
                            )

                    # Non-double-counted total (100 + 50 = 150) succeeds
                    ledger_id = uuid.uuid4()
                    await conn.execute(
                        text(
                            "INSERT INTO usage_ledger_events (id, request_id, inference_request_id, caller_kind, auth_method, "
                            "api_key_id, service_name, model, outcome, input_tokens, output_tokens, reasoning_tokens, total_tokens, "
                            "quota_day, quota_month) "
                            "VALUES (:lid, :rid, :iid, 'service', 'api_key_tier1', :kid, 'college-chatbot', 'vk-campus-reasoning', "
                            ":out, 100, 50, 20, :tot, :qday, :qmonth)"
                        ),
                        {
                            "lid": ledger_id,
                            "rid": req_id,
                            "iid": inf_id,
                            "kid": t1_key_id,
                            "out": UsageLedgerOutcome.COMPLETED.value,
                            "tot": calculate_billed_total_tokens(100, 50),
                            "qday": q_day,
                            "qmonth": q_month,
                        },
                    )

                    # Duplicate request_id rejected
                    with pytest.raises(IntegrityError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text(
                                    "INSERT INTO usage_ledger_events (request_id, inference_request_id, caller_kind, auth_method, "
                                    "api_key_id, service_name, model, outcome, input_tokens, output_tokens, reasoning_tokens, total_tokens, "
                                    "quota_day, quota_month) "
                                    "VALUES (:rid, :iid, 'service', 'api_key_tier1', :kid, 'college-chatbot', 'vk-campus-reasoning', "
                                    "'completed', 100, 50, 20, 150, :qday, :qmonth)"
                                ),
                                {"rid": req_id, "iid": inf_id, "kid": t1_key_id, "qday": q_day, "qmonth": q_month},
                            )

                    # Trigger rejects UPDATE, DELETE, and TRUNCATE even for migrator role
                    with pytest.raises(DBAPIError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text("UPDATE usage_ledger_events SET total_tokens = 1 WHERE id = :lid"),
                                {"lid": ledger_id},
                            )
                    with pytest.raises(DBAPIError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text("DELETE FROM usage_ledger_events WHERE id = :lid"),
                                {"lid": ledger_id},
                            )
                    with pytest.raises(DBAPIError):
                        async with conn.begin_nested():
                            await conn.execute(text("TRUNCATE TABLE usage_ledger_events"))

                    await tx.rollback()
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_quota_outbox_events_constraints_and_states_on_test_db() -> None:
    """Verify quota_outbox_events uniqueness, statuses, attempt_count, and retry timestamps."""
    test_db_url = _get_test_db_url()
    command.upgrade(_alembic_config(test_db_url), "head")

    async def _run() -> None:
        engine = create_async_engine(test_db_url)
        try:
            async with engine.connect() as conn:
                async with conn.begin() as tx:
                    eid = uuid.uuid4()
                    rid = f"outbox-req-{uuid.uuid4()}"
                    await conn.execute(
                        text(
                            "INSERT INTO quota_outbox_events (event_id, request_id, event_type, payload, status, attempt_count) "
                            "VALUES (:eid, :rid, 'usage_settlement', CAST(:payload AS jsonb), :st, 0)"
                        ),
                        {
                            "eid": eid,
                            "rid": rid,
                            "payload": '{"actual_tokens": 120, "reserved_tokens": 300}',
                            "st": QuotaOutboxStatus.PENDING.value,
                        },
                    )

                    # Duplicate event_id rejected
                    with pytest.raises(IntegrityError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text(
                                    "INSERT INTO quota_outbox_events (event_id, request_id, event_type, payload) "
                                    "VALUES (:eid, :rid2, 'usage_settlement', CAST('{}' AS jsonb))"
                                ),
                                {"eid": eid, "rid2": f"other-{uuid.uuid4()}"},
                            )

                    # Invalid status or negative attempt_count rejected
                    for bad_st, bad_att in (("bad_status", 0), ("pending", -1)):
                        with pytest.raises(IntegrityError):
                            async with conn.begin_nested():
                                await conn.execute(
                                    text(
                                        "INSERT INTO quota_outbox_events (request_id, event_type, payload, status, attempt_count) "
                                        "VALUES (:rid2, 'usage_settlement', CAST('{}' AS jsonb), :st, :att)"
                                    ),
                                    {"rid2": f"bad-{uuid.uuid4()}", "st": bad_st, "att": bad_att},
                                )

                    # Controlled updates: retry metadata -> published -> dead_letter transition support
                    next_retry = datetime.now(timezone.utc) + timedelta(seconds=30)
                    await conn.execute(
                        text(
                            "UPDATE quota_outbox_events SET attempt_count = 1, next_retry_at = :nr, "
                            "last_error_type = 'redis_timeout' WHERE event_id = :eid"
                        ),
                        {"nr": next_retry, "eid": eid},
                    )
                    await conn.execute(
                        text(
                            "UPDATE quota_outbox_events SET status = :st, published_at = now() WHERE event_id = :eid"
                        ),
                        {"st": QuotaOutboxStatus.PUBLISHED.value, "eid": eid},
                    )

                    dead_id = uuid.uuid4()
                    await conn.execute(
                        text(
                            "INSERT INTO quota_outbox_events (event_id, request_id, event_type, payload, status, attempt_count) "
                            "VALUES (:eid, :rid, 'usage_settlement', CAST('{}' AS jsonb), :st, 10)"
                        ),
                        {
                            "eid": dead_id,
                            "rid": f"dl-{uuid.uuid4()}",
                            "st": QuotaOutboxStatus.DEAD_LETTER.value,
                        },
                    )

                    await tx.rollback()
        finally:
            await engine.dispose()

    asyncio.run(_run())


@pytest.mark.asyncio
async def test_step6_database_privileges_and_immutability_on_vk_ai_db() -> None:
    """Verify vk_app_user least-privilege grants & usage_ledger_events immutability on live vk_ai_db inside rolled-back tx."""
    settings = get_settings()
    engine = create_async_engine(settings.database_url.get_secret_value())
    try:
        async with engine.connect() as conn:
            async with conn.begin() as tx:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT table_name, grantee, privilege_type "
                            "FROM information_schema.role_table_grants "
                            "WHERE table_schema = 'public' "
                            "AND table_name IN ('quota_policies', 'inference_requests', 'usage_ledger_events', 'quota_outbox_events') "
                            "AND grantee IN ('vk_app_user', 'PUBLIC')"
                        )
                    )
                ).all()

                grants: dict[str, dict[str, set[str]]] = {}
                for r in rows:
                    grants.setdefault(r.table_name, {}).setdefault(r.grantee, set()).add(r.privilege_type)

                assert grants["quota_policies"].get("vk_app_user") == {"SELECT", "INSERT", "UPDATE", "DELETE"}
                assert grants["inference_requests"].get("vk_app_user") == {"SELECT", "INSERT", "UPDATE"}
                assert grants["usage_ledger_events"].get("vk_app_user") == {"SELECT", "INSERT"}
                assert grants["quota_outbox_events"].get("vk_app_user") == {"SELECT", "INSERT", "UPDATE"}

                for tbl in ("quota_policies", "inference_requests", "usage_ledger_events", "quota_outbox_events"):
                    assert not grants[tbl].get("PUBLIC")
                    for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                        pub_has = (
                            await conn.execute(
                                text("SELECT has_table_privilege('public', :tbl, :priv)"),
                                {"tbl": tbl, "priv": priv},
                            )
                        ).scalar_one()
                        assert pub_has is False

                # Probe runtime INSERT/SELECT on usage_ledger_events + deny UPDATE/DELETE/TRUNCATE
                probe_uid = uuid.uuid4()
                probe_inf_id = uuid.uuid4()
                probe_req_id = f"priv-probe-{uuid.uuid4()}"
                await conn.execute(
                    text(
                        "INSERT INTO users (id, email, full_name, role, password_hash) "
                        "VALUES (:uid, :email, 'Priv Probe', 'student', 'h')"
                    ),
                    {"uid": probe_uid, "email": f"pp-{uuid.uuid4().hex[:8]}@vk.edu"},
                )
                await conn.execute(
                    text(
                        "INSERT INTO inference_requests (id, request_id, caller_kind, auth_method, user_id, model, status) "
                        "VALUES (:iid, :rid, 'user', 'jwt', :uid, 'vk-campus-default', 'CREATED')"
                    ),
                    {"iid": probe_inf_id, "rid": probe_req_id, "uid": probe_uid},
                )
                q_day, q_month = utc_quota_period()
                await conn.execute(
                    text(
                        "INSERT INTO usage_ledger_events (request_id, inference_request_id, caller_kind, auth_method, "
                        "user_id, model, outcome, input_tokens, output_tokens, reasoning_tokens, total_tokens, quota_day, quota_month) "
                        "VALUES (:rid, :iid, 'user', 'jwt', :uid, 'vk-campus-default', 'completed', 10, 20, 0, 30, :qday, :qmonth)"
                    ),
                    {"rid": probe_req_id, "iid": probe_inf_id, "uid": probe_uid, "qday": q_day, "qmonth": q_month},
                )
                selected_total = (
                    await conn.execute(
                        text("SELECT total_tokens FROM usage_ledger_events WHERE request_id = :rid"),
                        {"rid": probe_req_id},
                    )
                ).scalar_one()
                assert selected_total == 30

                for forbidden_sql in (
                    "UPDATE usage_ledger_events SET total_tokens = 0 WHERE request_id = :rid",
                    "DELETE FROM usage_ledger_events WHERE request_id = :rid",
                    "TRUNCATE TABLE usage_ledger_events",
                    "DELETE FROM inference_requests WHERE id = :iid",
                    "TRUNCATE TABLE quota_outbox_events",
                ):
                    with pytest.raises((ProgrammingError, DBAPIError)):
                        async with conn.begin_nested():
                            await conn.execute(
                                text(forbidden_sql), {"rid": probe_req_id, "iid": probe_inf_id}
                            )

                await tx.rollback()
    finally:
        await engine.dispose()

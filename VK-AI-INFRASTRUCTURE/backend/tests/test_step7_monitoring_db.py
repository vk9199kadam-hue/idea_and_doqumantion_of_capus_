"""Phase 7.1 real PostgreSQL tests verifying vk_monitoring_user isolation and pg_monitor views."""

import os
from urllib.parse import quote_plus, urlparse, urlunparse
from psycopg.errors import InsufficientPrivilege
import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import create_async_engine

POSTGRES_EXPORTER_PASSWORD = os.environ.get("POSTGRES_EXPORTER_PASSWORD", "").strip()
pytestmark = pytest.mark.skipif(
    not POSTGRES_EXPORTER_PASSWORD,
    reason="POSTGRES_EXPORTER_PASSWORD not set (pass -e POSTGRES_EXPORTER_PASSWORD=... to run Phase 7.1 DB privilege tests)",
)

SENSITIVE_TABLES = (
    "users",
    "refresh_sessions",
    "auth_audit_logs",
    "api_keys",
    "usage_ledger_events",
    "inference_requests",
    "quota_policies",
    "quota_outbox_events",
    "alembic_version",
    "infra_metadata",
)

TABLE_UPDATE_COLUMNS = {
    "users": "email",
    "refresh_sessions": "id",
    "auth_audit_logs": "id",
    "api_keys": "id",
    "usage_ledger_events": "id",
    "inference_requests": "id",
    "quota_policies": "id",
    "quota_outbox_events": "id",
    "alembic_version": "version_num",
    "infra_metadata": "key",
}


def _monitoring_test_db_url() -> str:
    test_db_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not test_db_url:
        pytest.fail("TEST_DATABASE_URL must be set for Phase 7.1 PostgreSQL monitoring role tests.")
    mon_user = os.environ.get("POSTGRES_EXPORTER_USER", "vk_monitoring_user").strip() or "vk_monitoring_user"
    mon_password = os.environ.get("POSTGRES_EXPORTER_PASSWORD", "").strip()
    if not mon_password:
        pytest.fail(
            "POSTGRES_EXPORTER_PASSWORD must be passed when running Phase 7.1 DB privilege tests."
        )
    parsed = urlparse(test_db_url)
    host_part = parsed.hostname or "postgres"
    if parsed.port:
        host_part = f"{host_part}:{parsed.port}"
    netloc = f"{quote_plus(mon_user)}:{quote_plus(mon_password)}@{host_part}"
    return urlunparse(parsed._replace(netloc=netloc))


def _assert_insufficient_privilege(exc_info: pytest.ExceptionInfo[ProgrammingError]) -> None:
    orig = exc_info.value.orig
    sqlstate = getattr(orig, "sqlstate", None)
    assert isinstance(orig, InsufficientPrivilege) or sqlstate == "42501", (
        f"Expected PostgreSQL InsufficientPrivilege (42501), got {orig!r} (sqlstate={sqlstate!r})"
    )


@pytest.mark.asyncio
async def test_monitoring_role_attributes_and_membership() -> None:
    test_db_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not test_db_url:
        pytest.fail("TEST_DATABASE_URL must be set.")
    mon_user = os.environ.get("POSTGRES_EXPORTER_USER", "vk_monitoring_user").strip() or "vk_monitoring_user"

    engine = create_async_engine(test_db_url)
    try:
        async with engine.connect() as conn:
            role_row = (
                await conn.execute(
                    text(
                        "SELECT rolcanlogin, rolinherit, rolsuper, rolcreatedb, "
                        "       rolcreaterole, rolreplication, rolbypassrls "
                        "FROM pg_roles WHERE rolname = :role"
                    ),
                    {"role": mon_user},
                )
            ).mappings().one_or_none()
            assert role_row is not None, f"Monitoring role {mon_user!r} does not exist."
            assert role_row["rolcanlogin"] is True
            assert role_row["rolinherit"] is True
            assert role_row["rolsuper"] is False
            assert role_row["rolcreatedb"] is False
            assert role_row["rolcreaterole"] is False
            assert role_row["rolreplication"] is False
            assert role_row["rolbypassrls"] is False

            memberships = (
                await conn.execute(
                    text(
                        "SELECT r.rolname "
                        "FROM pg_auth_members m "
                        "JOIN pg_roles r ON r.oid = m.roleid "
                        "JOIN pg_roles u ON u.oid = m.member "
                        "WHERE u.rolname = :role"
                    ),
                    {"role": mon_user},
                )
            ).scalars().all()
            assert set(memberships) == {"pg_monitor"}

            owned_count = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM pg_class c "
                        "JOIN pg_roles r ON r.oid = c.relowner "
                        "WHERE r.rolname = :role"
                    ),
                    {"role": mon_user},
                )
            ).scalar_one()
            assert owned_count == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_monitoring_role_can_query_pg_monitor_views_without_set_role() -> None:
    mon_url = _monitoring_test_db_url()
    engine = create_async_engine(mon_url)
    try:
        async with engine.connect() as conn:
            # Verify connection runs directly as vk_monitoring_user without SET ROLE
            current_user = (await conn.execute(text("SELECT current_user"))).scalar_one()
            assert current_user == os.environ.get("POSTGRES_EXPORTER_USER", "vk_monitoring_user").strip()

            db_stats = (await conn.execute(text("SELECT datname, numbackends FROM pg_stat_database LIMIT 5"))).all()
            assert len(db_stats) >= 1

            act_stats = (
                await conn.execute(
                    text(
                        "SELECT datname, state, query "
                        "FROM pg_stat_activity WHERE pid = pg_backend_pid()"
                    )
                )
            ).one()
            assert act_stats is not None

            table_stats = (
                await conn.execute(
                    text("SELECT schemaname, relname, n_live_tup FROM pg_stat_user_tables LIMIT 5")
                )
            ).all()
            assert isinstance(table_stats, list)

            bgwriter_stats = (
                await conn.execute(text("SELECT checkpoints_timed, checkpoints_req FROM pg_stat_bgwriter"))
            ).one()
            assert bgwriter_stats is not None

            pg_major = int(
                (await conn.execute(text("SHOW server_version_num"))).scalar_one()
            ) // 10000
            if pg_major >= 16:
                io_stats = (
                    await conn.execute(text("SELECT backend_type, object, reads FROM pg_stat_io LIMIT 5"))
                ).all()
                assert len(io_stats) >= 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_monitoring_role_denied_on_all_sensitive_tables_and_ddl() -> None:
    mon_url = _monitoring_test_db_url()
    engine = create_async_engine(mon_url)
    try:
        for table_name in SENSITIVE_TABLES:
            async with engine.connect() as conn:
                with pytest.raises(ProgrammingError) as select_exc:
                    await conn.execute(text(f"SELECT 1 FROM public.{table_name} LIMIT 1"))
                _assert_insufficient_privilege(select_exc)

            async with engine.connect() as conn:
                with pytest.raises(ProgrammingError) as insert_exc:
                    await conn.execute(text(f"INSERT INTO public.{table_name} DEFAULT VALUES"))
                _assert_insufficient_privilege(insert_exc)

            col_name = TABLE_UPDATE_COLUMNS[table_name]
            async with engine.connect() as conn:
                with pytest.raises(ProgrammingError) as update_exc:
                    await conn.execute(
                        text(f"UPDATE public.{table_name} SET {col_name} = {col_name} WHERE false")
                    )
                _assert_insufficient_privilege(update_exc)

            async with engine.connect() as conn:
                with pytest.raises(ProgrammingError) as delete_exc:
                    await conn.execute(text(f"DELETE FROM public.{table_name} WHERE false"))
                _assert_insufficient_privilege(delete_exc)

            async with engine.connect() as conn:
                with pytest.raises(ProgrammingError) as truncate_exc:
                    await conn.execute(text(f"TRUNCATE TABLE public.{table_name}"))
                _assert_insufficient_privilege(truncate_exc)

        async with engine.connect() as conn:
            with pytest.raises(ProgrammingError) as create_tbl_exc:
                await conn.execute(text("CREATE TABLE public._should_fail_mon_tbl (id INT)"))
            _assert_insufficient_privilege(create_tbl_exc)

        async with engine.connect() as conn:
            with pytest.raises(ProgrammingError) as create_schema_exc:
                await conn.execute(text("CREATE SCHEMA _should_fail_mon_schema"))
            _assert_insufficient_privilege(create_schema_exc)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_monitoring_role_no_public_grants_and_default_privilege_isolation() -> None:
    test_db_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not test_db_url:
        pytest.fail("TEST_DATABASE_URL must be set.")
    mon_url = _monitoring_test_db_url()
    mon_user = os.environ.get("POSTGRES_EXPORTER_USER", "vk_monitoring_user").strip() or "vk_monitoring_user"

    migrator_engine = create_async_engine(test_db_url)
    mon_engine = create_async_engine(mon_url)
    try:
        async with migrator_engine.connect() as conn:
            # Verify neither PUBLIC nor vk_monitoring_user has any privilege on sensitive tables
            for table_name in SENSITIVE_TABLES:
                for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                    mon_has = (
                        await conn.execute(
                            text("SELECT has_table_privilege(:role, :tbl, :priv)"),
                            {"role": mon_user, "tbl": f"public.{table_name}", "priv": priv},
                        )
                    ).scalar_one()
                    assert mon_has is False, f"{mon_user} unexpectedly has {priv} on {table_name}"

                    pub_has = (
                        await conn.execute(
                            text("SELECT has_table_privilege('public', :tbl, :priv)"),
                            {"tbl": f"public.{table_name}", "priv": priv},
                        )
                    ).scalar_one()
                    assert pub_has is False, f"PUBLIC unexpectedly has {priv} on {table_name}"

            schema_create_mon = (
                await conn.execute(
                    text("SELECT has_schema_privilege(:role, 'public', 'CREATE')"),
                    {"role": mon_user},
                )
            ).scalar_one()
            assert schema_create_mon is False

            schema_create_pub = (
                await conn.execute(
                    text("SELECT has_schema_privilege('public', 'public', 'CREATE')")
                )
            ).scalar_one()
            assert schema_create_pub is False

            # Verify pg_default_acl contains zero table/sequence grants to PUBLIC or vk_monitoring_user
            bad_default_acls = (
                await conn.execute(
                    text(
                        "SELECT defaclrole::regrole::text, defaclobjtype, defaclacl::text "
                        "FROM pg_default_acl "
                        "WHERE defaclacl::text ~ ('(^|[,{])(' || :mon_user || '=|=)')"
                    ),
                    {"mon_user": mon_user},
                )
            ).all()
            assert bad_default_acls == []

        # Create a disposable scratch table as vk_migrator and verify default denial for vk_monitoring_user
        scratch_tbl = "_pytest_step7_migrator_scratch"
        async with migrator_engine.begin() as conn:
            await conn.execute(text(f"CREATE TABLE public.{scratch_tbl} (id INT)"))
        try:
            async with mon_engine.connect() as mon_conn:
                with pytest.raises(ProgrammingError) as scratch_exc:
                    await mon_conn.execute(text(f"SELECT 1 FROM public.{scratch_tbl}"))
                _assert_insufficient_privilege(scratch_exc)
        finally:
            async with migrator_engine.begin() as conn:
                await conn.execute(text(f"DROP TABLE IF EXISTS public.{scratch_tbl}"))

        # Optionally verify vk_postgres_admin scratch table default denial if admin test URL provided
        admin_test_url = os.environ.get("POSTGRES_ADMIN_TEST_DATABASE_URL", "").strip()
        if admin_test_url:
            admin_engine = create_async_engine(admin_test_url)
            admin_scratch = "_pytest_step7_admin_scratch"
            try:
                async with admin_engine.begin() as conn:
                    await conn.execute(text(f"CREATE TABLE public.{admin_scratch} (id INT)"))
                try:
                    async with mon_engine.connect() as mon_conn:
                        with pytest.raises(ProgrammingError) as admin_scratch_exc:
                            await mon_conn.execute(text(f"SELECT 1 FROM public.{admin_scratch}"))
                        _assert_insufficient_privilege(admin_scratch_exc)
                finally:
                    async with admin_engine.begin() as conn:
                        await conn.execute(text(f"DROP TABLE IF EXISTS public.{admin_scratch}"))
            finally:
                await admin_engine.dispose()
    finally:
        await mon_engine.dispose()
        await migrator_engine.dispose()

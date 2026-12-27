"""Frozen producer tests; optional actual Alembic edge on a named disposable cluster only."""

import ast
import hashlib
import json
import os
from argparse import Namespace
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[2]
PATH = ROOT / "migrations/bridges/search_labels_0191.py"


def _matcher():
    # No Alembic/SQLAlchemy/settings imports for matcher-only tests. Execute
    # the exact pure definitions from the migration file.
    wanted = {"_SIGNATURES", "_positive_int", "_legacy_prefix"}
    nodes = [
        node
        for node in ast.parse(PATH.read_text()).body
        if (isinstance(node, ast.Assign) and node.targets[0].id in wanted)
        or (isinstance(node, ast.FunctionDef) and node.name in wanted)
    ]
    namespace = {"hashlib": hashlib}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(PATH), "exec"), namespace)
    return namespace["_legacy_prefix"]


def _source(platform, owner, query):
    prefix, namespace = {"vk": ("Поиск VK: ", "search"), "telegram": ("Поиск Telegram: ", "tg_search")}[platform]
    params = {"query": query, "mode": "auto"}
    if platform == "telegram":
        params.update(
            mode="user",
            token_owner=owner,
            telegram_authorization={"grant_id": 97, "authorization_revision": 3},
        )
    fingerprint = hashlib.sha256(query.encode()).hexdigest()[:32]
    return {
        "name": prefix + query[:180],
        "external_id": f"{namespace}:{owner}:{fingerprint}",
        "owner_user_id": owner,
        "platform": platform,
        "params": params,
    }


@pytest.mark.parametrize("platform", ["vk", "telegram"])
def test_exact_generator_with_unicode_truncation(platform):
    row = _source(platform, 15, "Ё🧵" * 93)
    prefix = _matcher()(row)
    assert prefix is not None
    assert row["name"][len(prefix) :] == row["params"]["query"][:180]


@pytest.mark.parametrize(
    "mutation",
    [
        {"name": "Поиск VK: дубль"},
        {"name": "Поиск по фразам: точное имя"},
        {"external_id": "search:15:" + "0" * 32},
        {"platform": "telegram"},
        {"owner_user_id": 16},
        {"owner_user_id": True},
        {"owner_user_id": None},
        {"params": [1, 2]},
        {"params": {"query": 4, "mode": "auto"}},
        {"params": {"query": "точное имя ", "mode": "auto"}},
        {"params": {"query": "точное имя", "mode": "auto", "unknown": True}},
        {"params": {"query": "точное имя", "mode": "user"}},
        {"params": {"query": "точное имя", "mode": None}},
    ],
)
def test_vk_custom_or_drifted_shape_stays_untouched(mutation):
    row = _source("vk", 15, "точное имя") | mutation
    assert _matcher()(row) is None


def test_original_vk_writer_with_no_explicit_mode():
    row = _source("vk", 15, "первая версия")
    del row["params"]["mode"]
    assert _matcher()(row) == "Поиск VK: "


@pytest.mark.parametrize("binding", [None, {"grant_id": True, "authorization_revision": 1}, {"grant_id": 1}])
def test_telegram_malformed_grant_shape_stays_untouched(binding):
    row = _source("telegram", 15, "фразы")
    row["params"]["telegram_authorization"] = binding
    assert _matcher()(row) is None


def test_telegram_other_actor_pin_stays_untouched():
    row = _source("telegram", 15, "фразы")
    row["params"]["token_owner"] = 16
    assert _matcher()(row) is None


def test_bad_unicode_after_truncation_stays_untouched():
    query = "а" * 180
    row = _source("vk", 15, query)
    row["params"]["query"] += "\ud800"
    assert _matcher()(row) is None


def test_actual_parent_upgrade_and_safe_downgrade_guards():
    # With --noconftest, this is the only DB test and a missing named target
    # skips it before importing application settings or touching any DB.
    url = os.environ.get("T155_TEST_DATABASE_URL")
    token = os.environ.get("T155_TEST_CLUSTER_NAME")
    if not url or not token:
        pytest.skip("requires an explicitly named, socket-only disposable t155_drill cluster")

    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    from app.core.config import settings
    from app.core.database import sync_database_url

    assert token.startswith("t155-") and len(token) > 25
    target = make_url(url)
    assert target.drivername == "postgresql+psycopg" and target.database == "t155_drill"
    assert not target.host and not target.port and target.query.get("host", "").startswith("/")
    assert set(target.query) <= {"host", "port"}
    assert not os.environ.get("PGHOSTADDR") and not os.environ.get("PGSERVICE")
    assert settings.DB_SCHEMA == "t155_drill" and make_url(sync_database_url(settings.POSTGRES_URL)) == target

    engine = create_engine(target)
    cfg = Config(str(ROOT / "tests/fixtures/historical/alembic.ini"), cmd_opts=Namespace(x=[]))
    try:
        with engine.connect() as conn, conn.begin():
            assert conn.scalar(
                text(
                    """
                    SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''
                       AND current_setting('cluster_name') = :token AND current_database() = 't155_drill'
                """
                ),
                {"token": token},
            )
            cfg.attributes["connection"] = conn
            assert conn.scalar(text("SELECT version_num FROM t155_drill.alembic_version")) == "0190"
            head = ScriptDirectory.from_config(cfg).get_current_head()
            assert ScriptDirectory.from_config(cfg).get_revision(head).down_revision == "0190"

            platform_rows = dict(conn.execute(text("SELECT platform_type::text, id FROM t155_drill.platforms")).all())
            for platform in ("vk", "telegram"):
                if platform not in platform_rows:
                    platform_rows[platform] = conn.scalar(
                        text(
                            """
                            INSERT INTO t155_drill.platforms(name,platform_type,base_url)
                            VALUES (:platform,CAST(:platform AS t155_drill.platform_type),'https://example.invalid')
                            RETURNING id
                        """
                        ),
                        {"platform": platform},
                    )
            role = conn.scalar(text("SELECT id FROM t155_drill.roles WHERE codename='user'"))
            if role is None:
                role = conn.scalar(text("INSERT INTO t155_drill.roles(codename) VALUES ('user') RETURNING id"))
            tag = f"t155-{uuid4().hex}"
            owner = conn.scalar(
                text(
                    """
                    INSERT INTO t155_drill.users(username,email,hashed_password,role_id,is_active)
                    VALUES (:tag,:email,'fixture-only',:role,true) RETURNING id
                """
                ),
                {"tag": tag, "email": f"{tag}@example.invalid", "role": role},
            )
            tenants = [
                conn.scalar(
                    text(
                        """
                        INSERT INTO t155_drill.tenants(name,slug,plan_holder_user_id)
                        VALUES (:tag,:tag,:owner) RETURNING id
                    """
                    ),
                    {"tag": f"{tag}-{i}", "owner": owner},
                )
                for i in range(3)
            ]

            for tenant in (tenants[0], tenants[2]):
                conn.execute(
                    text(
                        """
                        INSERT INTO t155_drill.tenant_users
                          (tenant_id,user_id,channel,external_user_id,is_active)
                        VALUES (:tenant,:owner,'web',:external,true)
                    """
                    ),
                    {"tenant": tenant, "owner": owner, "external": str(owner)},
                )

            def grant(*, state="active", grant_rev=3, auth_rev=3, tenant=tenants[0], active=True):
                authorization = conn.scalar(
                    text(
                        """
                        INSERT INTO t155_drill.personal_connector_authorizations
                          (owner_user_id,provider_id,auth_method,subject_key,state,revision,secret_encrypted)
                        VALUES (:owner,'telegram','mtproto',:subject,:state,:revision,'fixture-only')
                        RETURNING id
                    """
                    ),
                    {"owner": owner, "subject": uuid4().hex, "state": state, "revision": auth_rev},
                )
                return conn.scalar(
                    text(
                        """
                        INSERT INTO t155_drill.workspace_authorization_grants
                          (tenant_id,owner_user_id,authorization_id,authorization_revision,is_active)
                        VALUES (:tenant,:owner,:authorization,:revision,:active)
                        RETURNING id
                    """
                    ),
                    {
                        "tenant": tenant,
                        "owner": owner,
                        "authorization": authorization,
                        "revision": grant_rev,
                        "active": active,
                    },
                )

            pinned_grant = grant()

            def telegram(query, grant_id=pinned_grant, revision=3):
                row = _source("telegram", owner, query)
                row["params"]["telegram_authorization"] = {"grant_id": grant_id, "authorization_revision": revision}
                return row

            def insert(row, tenant, *, source_type="SEARCH", lane_private=False, active=True):
                return conn.scalar(
                    text(
                        """
                        INSERT INTO t155_drill.social_sources
                          (tenant_id,platform_id,source_type,external_id,name,params,owner_user_id,is_active,lane_private)
                        VALUES (:tenant,:platform_id,CAST(:source_type AS t155_drill.source_type),:external_id,:name,
                                CAST(:params AS json),:owner_user_id,:active,:lane_private)
                        RETURNING id
                    """
                    ),
                    {
                        **row,
                        "tenant": tenant,
                        "platform_id": platform_rows[row["platform"]],
                        "source_type": source_type,
                        "params": json.dumps(row["params"], ensure_ascii=False),
                        "active": active,
                        "lane_private": lane_private,
                    },
                )

            def rows():
                return dict(conn.execute(text("SELECT id, to_jsonb(s) FROM t155_drill.social_sources AS s")).all())

            def acl():
                return tuple(
                    conn.execute(text(f"SELECT id, xmin::text FROM t155_drill.{table} ORDER BY id")).all()
                    for table in ("permissions", "model_types")
                )

            # An ordinary populated table outside this migration's scope may
            # downgrade without relabeling or reconciliation.
            insert(_source("vk", owner, "обычная запись"), tenants[0], source_type="GROUP")
            ordinary = rows()
            permissions = acl()
            command.upgrade(cfg, head)
            command.downgrade(cfg, "0190")
            assert rows() == ordinary and acl() == permissions

            query = "Ё🧵" * 95
            expected = {
                insert(_source("vk", owner, query), tenants[0]): "Поиск по фразам: " + query[:180],
                insert(telegram("одна фраза"), tenants[0]): "Поиск по фразам: одна фраза",
            }
            original_vk = _source("vk", owner, "первая версия")
            del original_vk["params"]["mode"]
            expected[insert(original_vk, tenants[2])] = "Поиск по фразам: первая версия"
            # Same exact old generator shape, but this workspace does not
            # contain the owner as an active web member.
            insert(_source("vk", owner, "чужой участник"), tenants[1])
            # The owner has membership in both workspaces; only the first
            # has this exact grant. The other cannot inherit it.
            insert(telegram("чужой грант"), tenants[2])
            insert(telegram("неизвестный грант", grant_id=2_147_483_647), tenants[0])
            insert(telegram("устаревший пин", revision=2), tenants[0])
            insert(telegram("ревизия сменилась", grant_id=grant(auth_rev=4)), tenants[0])
            insert(telegram("отозванная авторизация", grant_id=grant(state="revoked")), tenants[0])
            insert(telegram("отозванный грант", grant_id=grant(active=False)), tenants[0])
            insert(_source("vk", owner, "архив"), tenants[0], active=False)
            insert(_source("vk", owner, query) | {"name": "Поиск VK: Отредактировано"}, tenants[2])
            insert(
                _source("telegram", owner, "уже канонический") | {"name": "Поиск по фразам: уже канонический"},
                tenants[1],
            )
            insert(
                _source("vk", owner, "ручная запись") | {"external_id": "custom-id"},
                tenants[0],
            )
            insert(_source("vk", owner, "личный источник"), tenants[0], lane_private=True, active=False)
            insert(
                _source("vk", owner, "подмена") | {"external_id": "tg_search:7:foobar", "platform": "telegram"},
                tenants[0],
            )
            before = rows()
            command.upgrade(cfg, head)
            after = rows()
            assert after == {
                key: row | {"name": expected[key]} if key in expected else row for key, row in before.items()
            }
            assert acl() == permissions
            assert conn.scalar(text("SELECT version_num FROM t155_drill.alembic_version")) == head

            # Renames after upgrade are not reversible from the display name.
            changed_id = next(iter(expected))
            conn.execute(
                text("UPDATE t155_drill.social_sources SET name='Вручную после обновления' WHERE id=:id"),
                {"id": changed_id},
            )
            after = rows()
            with pytest.raises(RuntimeError, match="restore the reviewed pre-upgrade backup"):
                with conn.begin_nested():
                    command.downgrade(cfg, "0190")
            assert rows() == after and acl() == permissions
            assert conn.scalar(text("SELECT version_num FROM t155_drill.alembic_version")) == head
            # All fixture data and the migration edge are rolled back with
            # this transaction (sequences are disposable).
            conn.rollback()
    finally:
        engine.dispose()

"""Rehearse a release transition on a private restore before applying it."""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from dotenv import load_dotenv
from rich.console import Console
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.pool import NullPool

from scripts.ops.preflight_db_upgrade import PUBLIC_FENCES, release_chain

ROOT = Path(__file__).resolve().parents[2]
console = Console(highlight=False, markup=False)
LEGACY = "0191"
INITIAL = "baseline_0191"
PARENT = "0190"


class Refusal(Exception):
    pass


def require(ok, message):
    if not ok:
        raise Refusal(message)


def step(number, title):
    console.print(f"  {number}/6  {'━' * number}{'─' * (6-number)}  {title}", style="bold cyan")


def run(*args, password=None):
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG") if key in os.environ}
    if password:
        env["PGPASSWORD"] = password
    try:
        return subprocess.run(args, env=env, capture_output=True, check=True, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.CalledProcessError):
        raise Refusal(f"{args[0]} завершился с ошибкой. Проверьте версию утилит, права и место на диске.") from None


def options(url):
    return (
        "-w",
        "-h",
        url.host or url.query["host"],
        "-p",
        str(url.port or 5432),
        "-U",
        url.username,
        "-d",
        url.database,
    )


def schema(url):
    ddl = run("pg_dump", *options(url), "--lock-wait-timeout=5s", "-s", "-n", "public", password=url.password)
    return hashlib.sha256(re.sub(rb"(?m)^\\(?:un)?restrict [A-Za-z0-9]+$", b"", ddl)).digest()


def engine(url):
    return create_engine(url, poolclass=NullPool, hide_parameters=True, connect_args={"connect_timeout": 5})


@contextmanager
def private_restore(archive, roles, locale, source):
    """Use the operator's local matching PostgreSQL binaries and a mode-0700 socket directory."""
    base = Path(tempfile.mkdtemp(prefix="rehearse-", dir="/tmp"))
    data = base / "data"
    user = "restore_" + os.urandom(8).hex()
    target = URL.create("postgresql+psycopg", username=user, database="postgres", query={"host": str(base)})
    try:
        run(
            "initdb",
            "-D",
            data,
            "-U",
            user,
            "-A",
            "trust",
            "-E",
            "UTF8",
            "--lc-collate",
            locale[0],
            "--lc-ctype",
            locale[1],
        )
        run("pg_ctl", "-D", data, "-l", base / "server.log", "-o", f"-h '' -k {base} -p 5432", "-w", "start")
        with engine(target).begin() as c:
            require(
                c.scalar(text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses')=''")),
                "Временная база не изолирована.",
            )
            for role in roles:
                c.exec_driver_sql("CREATE ROLE " + c.dialect.identifier_preparer.quote_identifier(role))
        run("pg_restore", *options(target), "--exit-on-error", archive)
        # PostgreSQL reparses CHECK expressions during restore (array casts and AND grouping).
        # Compare against a second, independent schema-only round trip on this server.
        reference = target.set(database="reference")
        run("createdb", "-w", "-h", str(base), "-p", "5432", "-U", user, "reference")
        contract = base / "schema.dump"
        run(
            "pg_dump",
            *options(source),
            "--lock-wait-timeout=5s",
            "-Fc",
            "-s",
            "-f",
            contract,
            password=source.password,
        )
        run("pg_restore", *options(reference), "--exit-on-error", contract)
        require(schema(reference) == schema(target), "Структура, владельцы или права копии отличаются.")
        yield target
    finally:
        if (data / "postmaster.pid").exists():
            run("pg_ctl", "-D", data, "-m", "fast", "-w", "stop")
        shutil.rmtree(base)


def revision(c):
    values = list(c.scalars(text("SELECT version_num FROM public.alembic_version")))
    require(len(values) == 1 and values[0] in [PARENT, LEGACY, *release_chain()], "Неизвестная ревизия.")
    return values[0]


def structure(url):
    raw = run("pg_dump", *options(url), "-s", "-n", "public", "-O", "-x", "--no-comments")
    # Historical functions include padding just inside the dollar quotes.
    # Preserve every internal byte, including whitespace inside SQL literals.
    raw = re.sub(rb"(?s)    AS \$\$(.*?)\$\$;", lambda m: b"    AS $$" + m[1].strip() + b"$$;", raw)
    return re.sub(rb"(?m)^\\(?:un)?restrict [A-Za-z0-9]+$", b"", raw)


def migrate(c, cfg, target):
    cfg.attributes["connection"] = c
    command.upgrade(cfg, target)
    require(revision(c) == target, "Не удалось установить ожидаемую ревизию.")


def reference_schema(copy, cfg, current, head):
    """Construct the release contract on the isolated socket, never on the operator database."""
    from migrations.current import baseline_0191 as root

    require(not copy.host and copy.query["host"].startswith("/tmp/rehearse-"), "Нужен изолированный кластер.")
    expected = copy.set(database="expected")
    run("createdb", "-w", "-h", copy.query["host"], "-U", copy.username, "-p", "5432", "expected")
    with engine(expected).begin() as c:
        # Only the disposable contract builder can render the frozen artifact on PG15.
        c.exec_driver_sql(
            "CREATE TABLE public.alembic_version (version_num varchar(32) NOT NULL "
            "CONSTRAINT alembic_version_pkc PRIMARY KEY)"
        )
        with c.connection.driver_connection.cursor() as cursor:
            cursor.execute(root._render_sql(root._SQL_PATH.read_bytes()), prepare=False)
        c.exec_driver_sql("SET LOCAL search_path=public")
        root._seed_reference(c)
        c.execute(text("INSERT INTO public.alembic_version VALUES (:revision)"), {"revision": INITIAL})
    if current not in (PARENT, LEGACY, INITIAL):
        with engine(expected).begin() as c:
            migrate(c, cfg, current)
    # Compare both after one dump/restore to normalize PostgreSQL's parsing of CHECK expressions.
    restored = copy.set(database="contract")
    run("createdb", "-w", "-h", copy.query["host"], "-U", copy.username, "-p", "5432", "contract")
    path = Path(copy.query["host"]) / "expected.dump"
    run("pg_dump", *options(expected), "-s", "-Fc", "-f", path)
    run("pg_restore", *options(restored), "--exit-on-error", path)
    require(structure(copy) == structure(restored), "Структура public отличается от эталона. Переход отменён.")
    if revision_target(current) != head:
        with engine(restored).begin() as c:
            c.execute(
                text("INSERT INTO public.alembic_version VALUES (:revision)"), {"revision": revision_target(current)}
            )
            migrate(c, cfg, head)
    return structure(restored)


def revision_target(current):
    return INITIAL if current in (PARENT, LEGACY) else current


def inventory(c):
    c.exec_driver_sql("SET LOCAL lock_timeout='5s'")
    c.exec_driver_sql("SET LOCAL row_security=off")
    c.exec_driver_sql("SET LOCAL timezone='UTC'")
    c.exec_driver_sql("SET LOCAL search_path=pg_catalog,public")
    rows = c.execute(
        text(
            """SELECT relname, relkind FROM pg_class WHERE relnamespace='public'::regnamespace
                              AND relkind IN ('r','S','p','m','f') ORDER BY relname"""
        )
    ).all()
    require(all(kind in ("r", "S") for _, kind in rows), "Неподдерживаемые типы таблиц.")
    tables = {name for name, kind in rows if kind == "r"}
    require(
        {"task_notes", "social_sources", "tasks", "alembic_version"} <= tables
        and not {"agent_tasks", "agent_task_sources", "sources"} & tables
        and c.scalar(text(PUBLIC_FENCES))
        and not c.scalar(text("SELECT to_regnamespace('t101_hold') IS NOT NULL")),
        "Ожидается завершённый переход T101.",
    )
    return rows


def permissions(c):
    return dict(
        c.exec_driver_sql(
            """
        SELECT relname, (pg_get_userbyid(relowner),relacl::text)::text
        FROM pg_class WHERE relnamespace='public'::regnamespace AND relkind IN ('r','S')
    """
        ).all()
    )


def columns(c):
    return dict(
        c.exec_driver_sql(
            """
        SELECT table_name, array_agg(column_name::text ORDER BY ordinal_position)
        FROM information_schema.columns WHERE table_schema='public' GROUP BY table_name
    """
        ).all()
    )


def snapshot(c, rows, original=None):
    state = {}
    for name, kind in rows:
        table = "public." + c.dialect.identifier_preparer.quote_identifier(name)
        if kind == "S":
            state[name] = tuple(c.exec_driver_sql(f"SELECT last_value,is_called FROM {table}").one())
        elif name != "alembic_version":
            expr = "to_jsonb(t) - 'name'" if name == "social_sources" else "to_jsonb(t)"
            source = table
            if original is not None:
                fields = ",".join(c.dialect.identifier_preparer.quote_identifier(k) for k in original[name])
                source = f"(SELECT {fields} FROM {table})"
            query = f"SELECT sha256(convert_to(({expr})::text,'UTF8')) AS digest FROM {source} t ORDER BY digest"
            digest = hashlib.sha256()
            count = 0
            for count, row in enumerate(c.exec_driver_sql(query), 1):
                digest.update(row[0])
            state[name] = (count, digest.digest())
    labels = dict(c.exec_driver_sql("SELECT id,name FROM public.social_sources").all())
    return state, labels


def verify_labels(before, after):
    require(before.keys() == after.keys(), "Изменился набор источников.")
    changed = 0
    for key, old in before.items():
        if old == after[key]:
            continue
        require(
            old
            and any(
                old.startswith(p) and after[key] == "Поиск по фразам: " + old[len(p) :]
                for p in ("Поиск VK: ", "Поиск Telegram: ")
            ),
            "Неожиданное изменение названия.",
        )
        changed += 1
    return changed


def upgrade(c, cfg, before, rows, current, head, original):
    require(revision(c) == current, "Исходная ревизия изменилась.")
    grants = permissions(c)
    if current == PARENT:
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        from migrations.bridges import search_labels_0191

        with Operations.context(MigrationContext.configure(c)):
            search_labels_0191.upgrade()
        require(
            c.exec_driver_sql("UPDATE public.alembic_version SET version_num='0191' WHERE version_num='0190'").rowcount
            == 1,
            "Не удалось завершить 0191.",
        )
    if current in (PARENT, LEGACY):
        require(
            c.exec_driver_sql(
                "UPDATE public.alembic_version SET version_num='baseline_0191' WHERE version_num='0191'"
            ).rowcount
            == 1,
            "Не удалось подтвердить 0191.",
        )
    require(revision(c) == revision_target(current), "Метка ревизии изменилась.")
    if revision_target(current) != head:
        migrate(c, cfg, head)
    require(grants.items() <= permissions(c).items(), "Изменились владельцы или права.")
    after = snapshot(c, rows, original)
    require(before[0] == after[0], "Изменились сохранённые данные или последовательности.")
    changed = verify_labels(before[1], after[1])
    require(not changed or current == PARENT, "Неожиданное изменение названий.")
    return after, changed


def lock(c, rows):
    c.exec_driver_sql("SET LOCAL lock_timeout='5s'")
    require(c.scalar(text("SELECT pg_try_advisory_xact_lock(1370093)")), "База занята другой проверкой.")
    names = ["public." + c.dialect.identifier_preparer.quote_identifier(n) for n, k in rows if k == "r"]
    c.exec_driver_sql("LOCK TABLE " + ",".join(names) + " IN SHARE ROW EXCLUSIVE MODE NOWAIT")


def archive_digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def execute(args):
    os.chdir(ROOT)
    load_dotenv(ROOT / ".env")
    from app.core.config import settings

    step(1, "Проверка подключения и версии")
    require(settings.DB_SCHEMA == "public", "Ожидается схема public.")
    url = make_url(settings.POSTGRES_URL)
    require(url.get_backend_name() == "postgresql", "Ожидается подключение PostgreSQL.")
    url = url.set(drivername="postgresql+psycopg")
    require(
        url.host in ("localhost", "127.0.0.1", "::1")
        and not url.query
        and url.username
        and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", url.database or "")
        and url.database not in ("postgres", "template0", "template1"),
        "Запустите на сервере БД с явным локальным POSTGRES_URL без параметров.",
    )
    for key in list(os.environ):
        if key.startswith("PG"):
            del os.environ[key]
    cfg = Config(str(ROOT / "alembic.ini"))
    head = release_chain()[-1]
    graph = ScriptDirectory.from_config(cfg)
    require(graph.get_heads() == [head] and graph.get_bases() == [INITIAL], "Проверьте цепочку миграций.")
    db = engine(url)
    with db.connect() as c:
        c.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        identity = c.execute(
            text(
                """SELECT current_database(),inet_server_port(),host(inet_server_addr()),
                    current_setting('server_version_num')::int,current_setting('server_encoding'),
                    datcollate,datctype,system_identifier
                    FROM pg_control_system(), pg_database WHERE datname=current_database()"""
            )
        ).one()
        require(
            identity[0] == url.database
            and identity[1] == (url.port or 5432)
            and identity[2] in ("127.0.0.1", "::1")
            and identity[3] // 10000 in (15, 16)
            and identity[4] == "UTF8",
            "Нужен локальный PostgreSQL 15/16 UTF8.",
        )
        url = url.set(host=identity[2])
        target = f"{url.host}:{identity[1]}/{url.database}/public"
        current = revision(c)
        console.print(f"       {target} · PostgreSQL {identity[3]//10000} · {current}")
        rows = inventory(c)
        roles = list(c.scalars(text("SELECT rolname FROM pg_roles WHERE left(rolname,3)<>'pg_'")))
        require(args.apply is None or args.apply == target, "Для записи укажите точный адрес из проверки.")
        if current == head:
            console.print(f"✓ Уже установлена {head}. Изменений нет.", style="green")
            return
        if not args.rehearse and not args.apply and not args.interactive_apply:
            console.print(f"План: {current} → {head}. Проверка без записи. Для прогона на копии добавьте --rehearse.")
            return
        step(2, "Резервная копия и контрольные суммы")
        require(os.geteuid() != 0, "Запускайте от обычного пользователя для initdb.")
        require(
            str(identity[3] // 10000) == run("initdb", "--version").decode().split()[2].split(".")[0],
            "Версия initdb должна совпадать с основной версией сервера.",
        )
        folder = Path(args.backups).expanduser().resolve()
        require(not folder.is_relative_to(ROOT), "Храните копию вне проекта.")
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        archive = Path(tempfile.mkdtemp(prefix=f"{url.database}-{current}-", dir=folder)) / "database.dump"
        console.print(str(archive), soft_wrap=True)
        snap = c.scalar(text("SELECT pg_export_snapshot()"))
        run(
            "pg_dump",
            *options(url),
            "--lock-wait-timeout=5s",
            "-Fc",
            "--snapshot",
            snap,
            "-f",
            archive,
            password=url.password,
        )
        archive.chmod(0o600)
        checksum = archive_digest(archive)
        archive.with_suffix(".sha256").write_text(f"{checksum}  {archive.name}\n")
        ddl = schema(url)
        grants = permissions(c)
        original = columns(c)
        before = snapshot(c, rows)
    step(3, "Восстановление в изолированном PostgreSQL")
    with private_restore(archive, roles, identity[5:7], url) as copy:
        expected = reference_schema(copy, cfg, current, head)
        restored_ddl = schema(copy)
        with engine(copy).begin() as c:
            lock(c, rows)
            require(inventory(c) == rows and snapshot(c, rows) == before, "Копия отличается от оригинала.")
            step(4, "Пробная миграция и сверка данных")
            after, changed = upgrade(c, cfg, before, rows, current, head, original)
            total = c.scalar(text("SELECT count(*) FROM public.social_sources WHERE source_type='SEARCH'"))
            console.print(f"       SEARCH: {total} · переименовано {changed} · без изменений {total-changed}")
        with engine(copy).connect() as check:
            final_rows = inventory(check)
        require(structure(copy) == expected, "Результат не совпадает с новой схемой.")
        if revision_target(current) == head:
            require(schema(copy) == restored_ddl, "После репетиции изменилась структура или права.")
    if args.interactive_apply:
        console.print("Для обновления введите адрес БД целиком. Enter отменяет запись.")
        console.print(target, soft_wrap=True)
        if input("Адрес: ").strip() != target:
            console.print("Запись отменена.")
            return
    elif not args.apply:
        console.print("✓ Проверено на копии. Для применения:", style="green")
        console.print(f"python -m scripts.ops.upgrade_existing --apply {target}", soft_wrap=True)
        return
    require(archive_digest(archive) == checksum, "Резервная копия изменилась.")
    step(5, "Блокировка записи и обновление оригинала")
    with engine(url).begin() as c:
        require(c.scalar(text("SELECT system_identifier FROM pg_control_system()")) == identity[7], "Сменился кластер.")
        lock(c, rows)
        require(
            inventory(c) == rows and schema(url) == ddl and snapshot(c, rows) == before,
            "Данные изменились. Повторите проверку.",
        )
        require(
            upgrade(c, cfg, before, rows, current, head, original) == (after, changed),
            "Результат отличается от репетиции.",
        )
    console.print("       Транзакция зафиксирована.", style="green")
    step(6, "Повторное подключение и проверка результата")
    with engine(url).connect() as c:
        require(
            inventory(c) == final_rows
            and grants.items() <= permissions(c).items()
            and revision(c) == head
            and snapshot(c, rows, original) == after
            and (revision_target(current) != head or schema(url) == ddl),
            "После фиксации обнаружено расхождение. Проверьте БД перед запуском.",
        )
    console.print(f"✓ Установлена {head}. Данные, последовательности и права сверены.", style="green")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--rehearse", action="store_true", help="test a private restore only")
    mode.add_argument("--interactive-apply", action="store_true", help="confirm the target after rehearsal")
    mode.add_argument("--apply", metavar="TARGET", help="repeat rehearsal, then apply to the exact printed target")
    parser.add_argument("--backups", default="~/.social-manager/backups")
    args = parser.parse_args()
    if args.interactive_apply and not sys.stdin.isatty():
        parser.error("Interactive apply requires a terminal")
    try:
        execute(args)
    except Refusal as e:
        console.print(f"✗ {e}", style="bold red")
        return 1
    except Exception as e:
        console.print(f"✗ {type(e).__name__}. Проверьте конфигурацию, блокировки и текущую ревизию.", style="bold red")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Rehearse the reviewed 0190 -> 0191 update on a private restore before applying it."""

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

from scripts.ops.preflight_db_upgrade import PUBLIC_FENCES

ROOT = Path(__file__).resolve().parents[2]
console = Console(highlight=False, markup=False)
HEAD = "0191"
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
    require(values in ([PARENT], [HEAD]), "Поддерживаются только 0190 и 0191. Сверьте историю миграций.")
    return values[0]


def inventory(c):
    c.exec_driver_sql("SET LOCAL lock_timeout='5s'")
    c.exec_driver_sql("SET LOCAL row_security=off")
    c.exec_driver_sql("SET LOCAL timezone='UTC'")
    c.exec_driver_sql("SET LOCAL search_path=pg_catalog,public")
    rows = c.execute(text("""SELECT relname, relkind FROM pg_class WHERE relnamespace='public'::regnamespace
                              AND relkind IN ('r','S','p','m','f') ORDER BY relname""")).all()
    require(all(kind in ("r", "S") for _, kind in rows), "Неподдерживаемые типы таблиц.")
    tables = {name for name, kind in rows if kind == "r"}
    require(
        len(tables) == 147
        and {"task_notes", "social_sources", "tasks", "alembic_version"} <= tables
        and not {"agent_tasks", "agent_task_sources", "sources"} & tables
        and c.scalar(text(PUBLIC_FENCES))
        and not c.scalar(text("SELECT to_regnamespace('t101_hold') IS NOT NULL")),
        "Ожидается завершённый переход T101 и 147 таблиц public.",
    )
    return rows


def snapshot(c, rows):
    state = {}
    for name, kind in rows:
        table = "public." + c.dialect.identifier_preparer.quote_identifier(name)
        if kind == "S":
            state[name] = tuple(c.exec_driver_sql(f"SELECT last_value,is_called FROM {table}").one())
        elif name != "alembic_version":
            expr = "to_jsonb(t) - 'name'" if name == "social_sources" else "to_jsonb(t)"
            query = f"SELECT sha256(convert_to(({expr})::text,'UTF8')) AS digest FROM {table} t ORDER BY digest"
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


def upgrade(c, cfg, before, rows):
    require(revision(c) == PARENT, "Исходная ревизия изменилась.")
    cfg.attributes["connection"] = c
    command.upgrade(cfg, HEAD)
    require(revision(c) == HEAD, "Миграция не достигла 0191.")
    after = snapshot(c, rows)
    require(before[0] == after[0], "Изменились сохранённые данные или последовательности.")
    return after, verify_labels(before[1], after[1])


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
    require(ScriptDirectory.from_config(cfg).get_heads() == [HEAD], "Нужен выпуск с исторической вершиной 0191.")
    db = engine(url)
    with db.connect() as c:
        c.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        identity = c.execute(text("""SELECT current_database(),inet_server_port(),host(inet_server_addr()),
                    current_setting('server_version_num')::int,current_setting('server_encoding'),
                    current_setting('lc_collate'),current_setting('lc_ctype'),system_identifier
                    FROM pg_control_system()""")).one()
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
        if current == HEAD:
            console.print("✓ Уже установлена 0191. Изменений нет.", style="green")
            return
        if not args.rehearse and not args.apply and not args.interactive_apply:
            console.print("План: 0190 → 0191. Проверка без записи. Для прогона на копии добавьте --rehearse.")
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
        archive = Path(tempfile.mkdtemp(prefix=f"{url.database}-0190-", dir=folder)) / "database.dump"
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
        before = snapshot(c, rows)
    step(3, "Восстановление в изолированном PostgreSQL")
    with private_restore(archive, roles, identity[5:7], url) as copy:
        restored_ddl = schema(copy)
        with engine(copy).begin() as c:
            lock(c, rows)
            require(inventory(c) == rows and snapshot(c, rows) == before, "Копия отличается от оригинала.")
            step(4, "Пробная миграция и сверка данных")
            after, changed = upgrade(c, cfg, before, rows)
            total = c.scalar(text("SELECT count(*) FROM public.social_sources WHERE source_type='SEARCH'"))
            console.print(f"       SEARCH: {total} · переименовано {changed} · без изменений {total-changed}")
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
        require(upgrade(c, cfg, before, rows) == (after, changed), "Результат отличается от репетиции.")
    console.print("       Транзакция зафиксирована.", style="green")
    step(6, "Повторное подключение и проверка результата")
    with engine(url).connect() as c:
        require(
            revision(c) == HEAD and inventory(c) == rows and snapshot(c, rows) == after and schema(url) == ddl,
            "После фиксации обнаружено расхождение. Проверьте БД перед запуском.",
        )
    console.print("✓ Установлена 0191. Данные, последовательности и права сверены.", style="green")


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

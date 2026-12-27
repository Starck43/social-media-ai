"""Interactive entry point for the test-host operator. Run from the release checkout."""

import json
import subprocess
import sys
from pathlib import Path

MENU = """
  Тестовый сервер  ·  выберите одно действие

  Существующая установка
    1  Диагностика PostgreSQL через pg_service.conf  ·  только чтение
    2  Проверка и репетиция до актуальной ревизии на копии  ·  POSTGRES_URL
    3  Обновление БД до актуальной ревизии после репетиции  ·  POSTGRES_URL

  Отдельный стенд Docker  ·  новая база
    4  Проверка Docker и план установки, затем выбор запуска
    5  Продолжить прерванную установку

    0  Выход
"""


def run(script, *args, capture=False):
    return subprocess.run(
        [sys.executable, "-m", f"scripts.ops.{script}", *args],
        stdout=subprocess.PIPE if capture else None,
        text=True,
    )


def diagnose():
    print("Введите имя секции подключения, без пароля и строки подключения.")
    args = [
        "--service=" + input("Секция: ").strip(),
        "--database=" + input("Имя БД: ").strip(),
        "--schema=" + (input("Схема [public]: ").strip() or "public"),
    ]
    file = input("Файл [~/.pg_service.conf]: ").strip()
    if file:
        args.append("--service-file=" + str(Path(file).expanduser()))
    ref = input("SHA старой версии или digest образа [пропустить]: ").strip()
    if ref:
        args.append("--build-ref=" + ref)
    result = run("preflight_db_upgrade", *args, capture=True)
    print(result.stdout.strip())
    if result.returncode:
        print("Остановитесь. Проверьте подключение и передайте результат диагностики ответственному за миграцию.")
        return result.returncode
    report = json.loads(result.stdout)
    status = report["status"]
    if status in ("REHEARSE_0191", "HISTORICAL_0191", "REHEARSE_RELEASE") and report.get("schema") != "public":
        print("Автоматическое обновление доступно только для public. Остановитесь.")
        return 2
    print(
        {
            "REHEARSE_0191": "Для public на хосте БД проверьте POSTGRES_URL и выберите 2 при следующем запуске.",
            "HISTORICAL_0191": "Выберите 2 для проверки перехода 0191 → Initial → актуальная ревизия.",
            "REHEARSE_RELEASE": "Выберите 2 для проверки новых миграций.",
            "INITIAL_PROFILE_ONLY": "Установлена актуальная ревизия. Обновление БД не требуется.",
        }.get(status, "Нужна отдельная репетиция на восстановленной копии. Не запускайте пункты 2 и 3.")
    )
    return 0


def install(resume):
    url = input("HTTPS-адрес отдельного стенда: ").strip()
    port = input("Локальный порт [18080]: ").strip() or "18080"
    args = [f"--public-url={url}", f"--port={port}"]
    if input("Docker без прав root? [да/нет, по умолчанию нет]: ").strip().lower() in ("да", "yes", "y"):
        args.append("--rootless")
    result = run("install_test_vps", *args, "--dry-run")
    if result.returncode:
        print("Проверьте Docker Engine 28+, локальный сокет, Compose 2.20+, Buildx и версию Git.")
        return result.returncode
    verb = "ПРОДОЛЖИТЬ" if resume else "СОЗДАТЬ"
    if input(f"Для запуска введите {verb}, иначе Enter для выхода: ").strip() != verb:
        print("Выполнена только проверка.")
        return 0
    if resume:
        args.append("--resume")
    return run("install_test_vps", *args).returncode


def main():
    if not sys.stdin.isatty():
        print("Меню требует интерактивного терминала.", file=sys.stderr)
        return 2
    print(MENU)
    choice = input("Номер [0]: ").strip()
    if choice in ("", "0"):
        return 0
    if choice == "1":
        return diagnose()
    if choice in ("2", "3"):
        from importlib.util import find_spec

        if any(find_spec(name) is None for name in ("alembic", "dotenv", "rich", "sqlalchemy", "psycopg")):
            print("Активируйте окружение Python проекта с зависимостями из requirements.txt.")
            return 2
        print(
            "Только для public после успешной диагностики и рекомендации пункта 2. Проверьте POSTGRES_URL в окружении проекта."
        )
        print("Подключение из пункта 1 не переносится. Нужны зависимости проекта и утилиты PostgreSQL.")
        if choice == "3":
            print("Сначала остановите запись в БД, включая API, фоновые процессы и задания.")
        if input("Для проверки и создания копии введите ДА: ").strip() != "ДА":
            return 0
        return run("upgrade_existing", "--interactive-apply" if choice == "3" else "--rehearse").returncode
    if choice in ("4", "5"):
        return install(choice == "5")
    print("Неизвестный пункт. Изменений нет.")
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (EOFError, KeyboardInterrupt):
        print("\nОперация прервана. Проверьте состояние перед повторным запуском.")
        raise SystemExit(130)

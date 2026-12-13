from .deps import (
    build_full_schema_sql,
    extract_plpgsql_body_deps,
    fetch_pg_catalog_deps,
)

import hashlib
import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
import typer
from rich.console import Console
from rich.table import Table

from .parser import (
    split_ddl,
    assemble_object,
    apply_task_sql_to_objects,
    split_task_sections,
    analyze_sql_composition,
    OverloadedFunctionError,
)

from .deps import extract_plpgsql_body_deps, fetch_pg_catalog_deps

from .config import load_profile


app = typer.Typer(
    help="DBR — Управление миграциями, задачами и релизами PostgreSQL"
)
task_app = typer.Typer(help="Управление задачами разработки")
release_app = typer.Typer(help="Управление релизами")
obj_app = typer.Typer(help="Работа с эталонными DDL объектов")

app.add_typer(task_app, name="task")
app.add_typer(release_app, name="release")
app.add_typer(obj_app, name="object")

console = Console()

DB_DSN = os.getenv(
    "DBR_DSN", "postgresql://postgres:postgres@localhost:5432/dev_db"
)
REPO_DIR = Path(os.getenv("DBR_REPO_DIR", "./db_repo"))

@app.callback()
def main_callback(
    env: str = typer.Option(
        None, "--env", "-e", help="Имя профиля БД из dbr.ini (dev, staging...)"
    ),
    config: Path = typer.Option(
        None, "--config", "-c", help="Путь к файлу конфигурации dbr.ini"
    ),
) -> None:
    """Загружает параметры подключения к выбранной БД из dbr.ini."""
    global DB_DSN, REPO_DIR
    try:
        DB_DSN, REPO_DIR = load_profile(env_name=env, config_path=config)
        # Export to os.environ so 'dbr web' (uvicorn) inherits the active profile
        os.environ["DBR_DSN"] = DB_DSN
        os.environ["DBR_REPO_DIR"] = str(REPO_DIR)
    except ValueError as err:
        console.print(f"[bold red]Ошибка конфигурации:[/bold red] {err}")
        raise typer.Exit(1)


def get_conn():
    return psycopg.connect(DB_DSN, row_factory=dict_row)


def calc_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sync_changes_to_db(cur, task_id: int, all_changes: list[dict]) -> None:
    for ch in all_changes:
        action = ch["action"]

        if action == "UPSERT":
            cur.execute(
                """
                INSERT INTO dbr_meta.objects
                    (schema_name, object_name, object_type, main_file)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (schema_name, object_name, object_type)
                DO UPDATE SET
                    main_file = EXCLUDED.main_file,
                    updated_at = now()
                RETURNING object_id
                """,
                (
                    ch["schema_name"],
                    ch["object_name"],
                    ch["object_type"],
                    ch["main_file"],
                ),
            )
            obj_id = cur.fetchone()["object_id"]

            cur.execute(
                "DELETE FROM dbr_meta.object_chunks WHERE object_id = %s",
                (obj_id,),
            )
            for chunk in ch["chunks"]:
                cur.execute(
                    """
                    INSERT INTO dbr_meta.object_chunks
                        (object_id, chunk_type, file_path, load_order, ref_comment)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (
                        obj_id,
                        chunk["type"],
                        chunk["path"],
                        chunk["order"],
                        chunk["ref"],
                    ),
                )

            cur.execute(
                """
                INSERT INTO dbr_meta.task_object_links
                    (task_id, object_id, action_type)
                VALUES (%s, %s, 'CREATE')
                ON CONFLICT (task_id, object_id)
                DO UPDATE SET action_type = 'CREATE'
                """,
                (task_id, obj_id),
            )

        elif action == "ADD_CHUNK":
            cur.execute(
                """
                SELECT object_id FROM dbr_meta.objects
                WHERE schema_name = %s
                  AND object_name = %s
                  AND object_type = %s
                """,
                (ch["schema_name"], ch["object_name"], ch["object_type"]),
            )
            row = cur.fetchone()
            if row:
                obj_id = row["object_id"]
                cur.execute(
                    """
                    SELECT COALESCE(MAX(load_order), 1) + 1 AS next_ord
                    FROM dbr_meta.object_chunks
                    WHERE object_id = %s
                    """,
                    (obj_id,),
                )
                next_ord = cur.fetchone()["next_ord"]
                chunk = ch["chunk"]

                cur.execute(
                    """
                    INSERT INTO dbr_meta.object_chunks
                        (object_id, chunk_type, file_path, load_order, ref_comment)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (object_id, file_path) DO NOTHING
                    """,
                    (
                        obj_id,
                        chunk["type"],
                        chunk["path"],
                        next_ord,
                        chunk["ref"],
                    ),
                )
                cur.execute(
                    """
                    INSERT INTO dbr_meta.task_object_links
                        (task_id, object_id, action_type)
                    VALUES (%s, %s, 'ALTER')
                    ON CONFLICT (task_id, object_id) DO NOTHING
                    """,
                    (task_id, obj_id),
                )

        elif action == "DROP_CHUNK":
            cur.execute(
                """
                SELECT object_id FROM dbr_meta.objects
                WHERE schema_name = %s
                  AND object_name = %s
                  AND object_type = %s
                """,
                (ch["schema_name"], ch["object_name"], ch["object_type"]),
            )
            row = cur.fetchone()
            if row:
                cur.execute(
                    """
                    DELETE FROM dbr_meta.object_chunks
                    WHERE object_id = %s AND file_path = %s
                    """,
                    (row["object_id"], ch["path"]),
                )

        elif action == "ALTER_TABLE":
            cur.execute(
                """
                SELECT object_id FROM dbr_meta.objects
                WHERE schema_name = %s
                  AND object_name = %s
                  AND object_type = 'TABLE'
                """,
                (ch["schema_name"], ch["object_name"]),
            )
            row = cur.fetchone()
            if row:
                cur.execute(
                    """
                    UPDATE dbr_meta.objects
                    SET updated_at = now()
                    WHERE object_id = %s
                    """,
                    (row["object_id"],),
                )
                cur.execute(
                    """
                    INSERT INTO dbr_meta.task_object_links
                        (task_id, object_id, action_type)
                    VALUES (%s, %s, 'ALTER')
                    ON CONFLICT (task_id, object_id) DO NOTHING
                    """,
                    (task_id, row["object_id"]),
                )

        elif action == "DROP":
            cur.execute(
                """
                DELETE FROM dbr_meta.objects
                WHERE schema_name = %s
                  AND object_name = %s
                  AND object_type = %s
                """,
                (ch["schema_name"], ch["object_name"], ch["object_type"]),
            )

def _refresh_dependency_graph(cur) -> int:
    """Rebuilds dbr_meta.object_dependencies from pg_catalog and PL/pgSQL ASTs."""
    objects_dir = REPO_DIR / "objects"
    cur.execute("DELETE FROM dbr_meta.object_dependencies")

    cur.execute(
        """
        SELECT object_id, schema_name, object_name, object_type, main_file
        FROM dbr_meta.objects
        """
    )
    all_objs = cur.fetchall()
    obj_lookup = {
        (o["schema_name"], o["object_name"], o["object_type"]): o["object_id"]
        for o in all_objs
    }

    edges: set[tuple[int, int, str]] = set()

    # 1. Catalog dependencies: TRIGGER_FUNC, CHECK_FUNC, VIEW -> TABLE
    for row in fetch_pg_catalog_deps(cur):
        src_id = obj_lookup.get(
            (row["src_schema"], row["src_name"], row["src_type"])
        )
        dst_id = obj_lookup.get(
            (row["dst_schema"], row["dst_name"], row["dst_type"])
        )
        if src_id and dst_id and src_id != dst_id:
            edges.add((src_id, dst_id, row["dep_type"]))

    # 2. PL/pgSQL & SQL function bodies: USES_TABLE, CALLS_FUNC
    for obj in all_objs:
        if obj["object_type"] != "FUNCTION":
            continue

        func_file = objects_dir / obj["main_file"]
        if not func_file.exists():
            continue

        ddl_text = func_file.read_text(encoding="utf-8")
        for dep in extract_plpgsql_body_deps(ddl_text):
            dst_id = obj_lookup.get(
                (dep["target_schema"], dep["target_name"], dep["target_type"])
            )
            if dst_id and dst_id != obj["object_id"]:
                edges.add((obj["object_id"], dst_id, dep["dep_type"]))

    for src_id, dst_id, dep_type in sorted(edges):
        cur.execute(
            """
            INSERT INTO dbr_meta.object_dependencies
                (object_id, depends_on_id, dependency_type)
            VALUES (%s, %s, %s)
            ON CONFLICT (object_id, depends_on_id, dependency_type) DO NOTHING
            """,
            (src_id, dst_id, dep_type),
        )

    return len(edges)



# ============================================================================
# 1. ОБЪЕКТЫ
# ============================================================================


@obj_app.command("init-from-dump")
def init_from_dump(
    dump_file: Path = typer.Argument(
        ..., help="Путь к файлу дампа pg_dump -s"
    ),
):
    """Распиливает первичный дамп на атомарные DDL и регистрирует в dbr_meta."""
    objects_dir = REPO_DIR / "objects"
    try:
        parsed_objects = split_ddl(dump_file, objects_dir)
    except OverloadedFunctionError as e:
        console.print(f"[bold yellow]ПРЕДУПРЕЖДЕНИЕ:[/bold yellow] [red]{e}[/red]")
        raise typer.Exit(1)

    with get_conn() as conn, conn.cursor() as cur:
        for obj in parsed_objects:
            cur.execute(
                """
                INSERT INTO dbr_meta.objects
                    (schema_name, object_name, object_type, main_file)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (schema_name, object_name, object_type)
                DO UPDATE SET
                    main_file = EXCLUDED.main_file,
                    updated_at = now()
                RETURNING object_id
                """,
                (
                    obj["schema_name"],
                    obj["object_name"],
                    obj["object_type"],
                    obj["main_file"],
                ),
            )
            obj_id = cur.fetchone()["object_id"]

            cur.execute(
                "DELETE FROM dbr_meta.object_chunks WHERE object_id = %s",
                (obj_id,),
            )
            for ch in obj["chunks"]:
                cur.execute(
                    """
                    INSERT INTO dbr_meta.object_chunks
                        (object_id, chunk_type, file_path, load_order, ref_comment)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (
                        obj_id,
                        ch["type"],
                        ch["path"],
                        ch["order"],
                        ch["ref"],
                    ),
                )
        deps_count = _refresh_dependency_graph(cur)
        conn.commit()

    count = len(parsed_objects)
    console.print(
        f"[green]Разобрано объектов: {count}, "
        f"найдено зависимостей: {deps_count}[/green]"
    )

@obj_app.command("get")
def get_full_object(
    full_name: str = typer.Argument(..., help="Имя объекта: schema.name"),
):
    """Собирает полный SQL объекта со всеми ссылками @dbr-ref."""
    if "." in full_name:
        schema, name = full_name.split(".", 1)
    else:
        schema, name = "public", full_name

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT main_file FROM dbr_meta.objects
            WHERE schema_name = %s AND object_name = %s
            """,
            (schema, name),
        )
        row = cur.fetchone()
        if not row:
            console.print(
                f"[red]Объект {schema}.{name} не найден в реестре.[/red]"
            )
            raise typer.Exit(1)

    objects_dir = REPO_DIR / "objects"
    full_sql = assemble_object(objects_dir / row["main_file"], objects_dir)
    console.print(full_sql)

@obj_app.command("deps")
def get_object_deps(
    full_name: str = typer.Argument(..., help="Имя объекта: schema.name"),
):
    """Показывает входящие и исходящие зависимости объекта."""
    if "." in full_name:
        schema, name = full_name.split(".", 1)
    else:
        schema, name = "public", full_name

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT object_id, object_type FROM dbr_meta.objects
            WHERE schema_name = %s AND object_name = %s
            """,
            (schema, name),
        )
        obj = cur.fetchone()
        if not obj:
            console.print(
                f"[red]Объект {schema}.{name} не найден в реестре.[/red]"
            )
            raise typer.Exit(1)

        obj_id = obj["object_id"]

        # Outgoing: what this object depends on
        cur.execute(
            """
            SELECT d.dependency_type, o.object_type,
                   o.schema_name || '.' || o.object_name AS target
            FROM dbr_meta.object_dependencies d
            JOIN dbr_meta.objects o ON o.object_id = d.depends_on_id
            WHERE d.object_id = %s
            ORDER BY d.dependency_type, target
            """,
            (obj_id,),
        )
        outgoing = cur.fetchall()

        # Incoming: what depends on this object
        cur.execute(
            """
            SELECT d.dependency_type, o.object_type,
                   o.schema_name || '.' || o.object_name AS source
            FROM dbr_meta.object_dependencies d
            JOIN dbr_meta.objects o ON o.object_id = d.object_id
            WHERE d.depends_on_id = %s
            ORDER BY d.dependency_type, source
            """,
            (obj_id,),
        )
        incoming = cur.fetchall()

    out_tbl = Table(title=f"{schema}.{name} ({obj['object_type']}) зависит от:")
    out_tbl.add_column("Тип связи")
    out_tbl.add_column("Тип объекта")
    out_tbl.add_column("Объект")
    for r in outgoing:
        out_tbl.add_row(r["dependency_type"], r["object_type"], r["target"])
    console.print(out_tbl)

    in_tbl = Table(title=f"От {schema}.{name} зависят:")
    in_tbl.add_column("Тип связи")
    in_tbl.add_column("Тип объекта")
    in_tbl.add_column("Объект")
    for r in incoming:
        in_tbl.add_row(r["dependency_type"], r["object_type"], r["source"])
    console.print(in_tbl)

@obj_app.command("build-all")
def build_all_objects(
    out_file: Path = typer.Option(
        Path("full_schema.sql"), "--out", "-o", help="Итоговый SQL-файл полной схемы"
    ),
):
    """Собирает единый DDL-скрипт всей БД в топологическом порядке зависимостей."""
    objects_dir = REPO_DIR / "objects"
    with get_conn() as conn, conn.cursor() as cur:
        full_sql = build_full_schema_sql(cur, objects_dir)

    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(full_sql, encoding="utf-8")
    console.print(
        f"[bold green]Полная схема БД собрана в файл: {out_file}[/bold green]"
    )


# ============================================================================
# 2. ЗАДАЧИ
# ============================================================================


@task_app.command("new")
def task_new(
    jira_key: str = typer.Argument(..., help="Код задачи (PROJ-123)"),
    jira_url: str = typer.Option(..., "--url", "-u", help="Ссылка на Jira"),
    desc: str = typer.Option("", "--desc", "-d", help="Описание"),
):
    """Создает шаблон SQL-файла задачи с секциями @dbr-up и @dbr-down."""
    tasks_dir = REPO_DIR / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    file_path = tasks_dir / f"{jira_key}.sql"

    if file_path.exists():
        console.print(
            f"[red]Ошибка: файл для задачи {jira_key} ({file_path}) "
            f"уже существует на диске.[/red]"
        )
        raise typer.Exit(1)

    with get_conn() as conn, conn.cursor() as cur:
        # 1. Проверяем, нет ли уже активной задачи с таким же номером в БД
        cur.execute(
            """
            SELECT task_id, status FROM dbr_meta.tasks
            WHERE jira_key = %s AND status <> 'REVERTED'
            """,
            (jira_key,),
        )
        existing = cur.fetchone()
        if existing:
            console.print(
                f"[bold red]Ошибка:[/bold red] задача [yellow]{jira_key}[/yellow] "
                f"уже существует в DBR (ID #{existing['task_id']}, "
                f"статус: {existing['status']}).\n"
                f"Повторное создание активной задачи запрещено. "
                f"Для внесения правок используйте [cyan]--patch[/cyan] "
                f"или отмените её через [cyan]dbr task revert {jira_key}[/cyan]."
            )
            raise typer.Exit(1)

        # 2. Создаем запись в БД и только после этого записываем файл
        try:
            cur.execute(
                """
                INSERT INTO dbr_meta.tasks
                    (jira_key, jira_url, description, status)
                VALUES (%s, %s, %s, 'DRAFT')
                RETURNING task_id
                """,
                (jira_key, jira_url, desc),
            )
            task_id = cur.fetchone()["task_id"]
            conn.commit()
        except psycopg.errors.UniqueViolation:
            conn.rollback()
            console.print(
                f"[bold red]Ошибка:[/bold red] задача [yellow]{jira_key}[/yellow] "
                f"уже зарегистрирована в базе данных."
            )
            raise typer.Exit(1)

    template = (
        f"-- Jira: {jira_url}\n"
        f"-- Task: {jira_key}\n"
        f"-- Description: {desc}\n\n"
        f"-- @dbr-up\n"
        f"-- Напишите здесь DDL и DML для накатки в релиз\n\n\n"
        f"-- @dbr-down\n"
        f"-- Напишите здесь явный откат структуры и данных "
        f"(выполняется при task revert)\n"
    )
    file_path.write_text(template, encoding="utf-8")

    console.print(
        f"[green]Создана задача #{task_id} ({jira_key}). "
        f"Файл: {file_path}[/green]"
    )



@task_app.command("apply")
def task_apply(
    jira_key: str = typer.Argument(..., help="Код задачи (PROJ-123)"),
    patch: bool = typer.Option(
        False,
        "--patch",
        help="Применить как дополнительный патч (seq_num + 1)",
    ),
):
    """Проверяет на перегрузки функций, накатывает @dbr-up на DEV."""
    tasks_dir = REPO_DIR / "tasks"
    objects_dir = REPO_DIR / "objects"

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT task_id FROM dbr_meta.tasks
            WHERE jira_key = %s AND status <> 'REVERTED'
            """,
            (jira_key,),
        )
        task = cur.fetchone()
        if not task:
            console.print(f"[red]Активная задача {jira_key} не найдена.[/red]")
            raise typer.Exit(1)

        task_id = task["task_id"]
        cur.execute(
            """
            SELECT COALESCE(MAX(seq_num), 0) AS max_seq
            FROM dbr_meta.task_scripts
            WHERE task_id = %s
            """,
            (task_id,),
        )
        max_seq = cur.fetchone()["max_seq"]

        if patch:
            seq_num = max_seq + 1
            file_name = f"{jira_key}_fix{seq_num - 1}.sql"
        else:
            seq_num = 1
            file_name = f"{jira_key}.sql"

        file_path = tasks_dir / file_name
        if not file_path.exists():
            console.print(f"[red]Не найден файл {file_path}[/red]")
            raise typer.Exit(1)

        raw_content = file_path.read_text(encoding="utf-8")
        up_sql, down_sql = split_task_sections(raw_content)

        if not up_sql:
            console.print("[red]Секция @dbr-up пуста![/red]")
            raise typer.Exit(1)

        try:
            apply_task_sql_to_objects(up_sql, objects_dir, dry_run=True)
        except OverloadedFunctionError as e:
            console.print(
                f"[bold yellow]ПРЕДУПРЕЖДЕНИЕ:[/bold yellow] [red]{e}[/red]"
            )
            raise typer.Exit(1)

        try:
            cur.execute(up_sql)
        except Exception as e:
            conn.rollback()
            console.print(
                f"[bold red]Ошибка выполнения @dbr-up на DEV:[/bold red]\n{e}"
            )
            raise typer.Exit(1)

        checksum = calc_sha256(up_sql)
        cur.execute(
            """
            INSERT INTO dbr_meta.task_scripts (
                task_id, seq_num, file_name, sql_content,
                down_sql_content, checksum, applied_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, now())
            ON CONFLICT (task_id, seq_num)
            DO UPDATE SET
                sql_content = EXCLUDED.sql_content,
                down_sql_content = EXCLUDED.down_sql_content,
                checksum = EXCLUDED.checksum,
                applied_at = now()
            """,
            (task_id, seq_num, file_name, up_sql, down_sql, checksum),
        )
        cur.execute(
            "UPDATE dbr_meta.tasks SET status = 'TESTING' WHERE task_id = %s",
            (task_id,),
        )
        conn.commit()

    console.print(
        f"[green]Скрипт {file_name} (@dbr-up) накачен на DEV. "
        f"Статус: TESTING.[/green]"
    )


@task_app.command("register")
def task_register(
    jira_key: str = typer.Argument(..., help="Код задачи (PROJ-123)"),
    force: bool = typer.Option(
        False,
        "--force",
        help="Игнорировать отсутствие блока @dbr-down при наличии DML",
    ),
):
    """Фиксирует задачу в DBR и обновляет эталонные DDL (без DML)."""
    objects_dir = REPO_DIR / "objects"

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT task_id, status FROM dbr_meta.tasks
            WHERE jira_key = %s AND status <> 'REVERTED'
            """,
            (jira_key,),
        )
        task = cur.fetchone()
        if not task or task["status"] != "TESTING":
            console.print(
                "[red]Регистрировать можно только задачу в статусе TESTING.[/red]"
            )
            raise typer.Exit(1)

        task_id = task["task_id"]
        cur.execute(
            """
            SELECT seq_num, file_name, sql_content, down_sql_content
            FROM dbr_meta.task_scripts
            WHERE task_id = %s
            ORDER BY seq_num
            """,
            (task_id,),
        )
        scripts = cur.fetchall()

        for sc in scripts:
            comp = analyze_sql_composition(sc["sql_content"])
            down_raw = sc["down_sql_content"]
            has_down = bool(down_raw and down_raw.strip())
            if comp["has_dml"] and not has_down and not force:
                console.print(
                    f"[bold red]Блокировка регистрации:[/bold red] "
                    f"файл {sc['file_name']} содержит DML, но блок "
                    f"[yellow]-- @dbr-down[/yellow] пуст. "
                    f"Напишите откат данных и выполните [cyan]task apply[/cyan]."
                )
                raise typer.Exit(1)

        try:
            all_changes = []
            for sc in scripts:
                changes = apply_task_sql_to_objects(
                    sc["sql_content"], objects_dir, dry_run=False
                )
                all_changes.extend(changes)
        except OverloadedFunctionError as e:
            conn.rollback()
            console.print(
                f"[bold yellow]ПРЕДУПРЕЖДЕНИЕ:[/bold yellow] [red]{e}[/red]"
            )
            raise typer.Exit(1)

        _sync_changes_to_db(cur, task_id, all_changes)
        _refresh_dependency_graph(cur)
        cur.execute(
            """
            UPDATE dbr_meta.tasks
            SET status = 'REGISTERED', registered_at = now()
            WHERE task_id = %s
            """,
            (task_id,),
        )
        conn.commit()


    console.print(
        f"[bold green]Задача {jira_key} зарегистрирована в DBR![/bold green]"
    )


@task_app.command("revert")
def task_revert(
    jira_key: str = typer.Argument(..., help="Код задачи для отмены"),
    override_file: Path = typer.Option(
        None, "--file", "-f", help="Внешний файл отката вместо @dbr-down"
    ),
):
    """Откатывает задачу на DEV (структуру и данные) и обновляет objects/."""
    objects_dir = REPO_DIR / "objects"

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT task_id, status FROM dbr_meta.tasks
            WHERE jira_key = %s AND status <> 'REVERTED'
            """,
            (jira_key,),
        )
        task = cur.fetchone()
        if not task:
            console.print(f"[red]Активная задача {jira_key} не найдена.[/red]")
            raise typer.Exit(1)

        task_id = task["task_id"]
        if override_file:
            full_revert_sql = override_file.read_text(encoding="utf-8")
        else:
            cur.execute(
                """
                SELECT file_name, down_sql_content
                FROM dbr_meta.task_scripts
                WHERE task_id = %s
                ORDER BY seq_num DESC
                """,
                (task_id,),
            )
            scripts = cur.fetchall()
            down_blocks = [
                s["down_sql_content"]
                for s in scripts
                if s["down_sql_content"] and s["down_sql_content"].strip()
            ]
            if not down_blocks:
                console.print(
                    f"[red]У задачи {jira_key} нет заполненных секций "
                    f"@dbr-down. Укажите файл через --file.[/red]"
                )
                raise typer.Exit(1)

            full_revert_sql = "\n\n".join(down_blocks)

        cur.execute(
            "DELETE FROM dbr_meta.release_tasks WHERE task_id = %s",
            (task_id,),
        )

        try:
            cur.execute(full_revert_sql)
        except Exception as e:
            conn.rollback()
            console.print(
                f"[bold red]Ошибка выполнения скрипта отката на DEV:[/bold red]\n{e}"
            )
            raise typer.Exit(1)

        if task["status"] == "REGISTERED":
            try:
                rev_changes = apply_task_sql_to_objects(
                    full_revert_sql, objects_dir, dry_run=False
                )
                _sync_changes_to_db(cur, task_id, rev_changes)
                _refresh_dependency_graph(cur)
            except OverloadedFunctionError as e:
                conn.rollback()
                console.print(
                    f"[bold yellow]ПРЕДУПРЕЖДЕНИЕ:[/bold yellow] [red]{e}[/red]"
                )
                raise typer.Exit(1)

        cur.execute(
            """
            UPDATE dbr_meta.tasks
            SET status = 'REVERTED', revert_sql = %s
            WHERE task_id = %s
            """,
            (full_revert_sql, task_id),
        )
        conn.commit()

    console.print(
        f"[yellow]Задача {jira_key} полностью отменена "
        f"(структура и данные на DEV восстановлены).[/yellow]"
    )


# ============================================================================
# 3. РЕЛИЗЫ
# ============================================================================


@release_app.command("create")
def release_create(
    version: str = typer.Argument(..., help="Тег версии (v1.0.0)"),
    exclude: list[str] = typer.Option(
        [], "--exclude", "-e", help="Задачи Jira, которые НЕ включать"
    ),
):
    """Создает релиз из свободных зарегистрированных задач."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM dbr_meta.v_unreleased_tasks ORDER BY registered_at"
        )
        candidates = [
            t for t in cur.fetchall() if t["jira_key"] not in exclude
        ]
        if not candidates:
            console.print(
                "[yellow]Нет свободных зарегистрированных задач "
                "для включения в релиз.[/yellow]"
            )
            raise typer.Exit(0)

        cur.execute(
            """
            INSERT INTO dbr_meta.releases (version_tag, status)
            VALUES (%s, 'DRAFT')
            RETURNING release_id
            """,
            (version,),
        )
        rel_id = cur.fetchone()["release_id"]
        for order, t in enumerate(candidates, start=1):
            cur.execute(
                """
                INSERT INTO dbr_meta.release_tasks
                    (release_id, task_id, execution_order)
                VALUES (%s, %s, %s)
                """,
                (rel_id, t["task_id"], order),
            )
        conn.commit()

    table = Table(title=f"Создан релиз {version} (статус: DRAFT)")
    table.add_column("Порядок", justify="right")
    table.add_column("Jira Key")
    table.add_column("Описание")
    for idx, t in enumerate(candidates, start=1):
        table.add_row(str(idx), t["jira_key"], t["description"] or "")
    console.print(table)


@release_app.command("add-task")
def release_add_task(version: str, jira_key: str):
    """Добавляет задачу в DRAFT-релиз."""
    with get_conn() as conn, conn.cursor() as cur:
        try:
            cur.execute(
                "SELECT release_id FROM dbr_meta.releases WHERE version_tag = %s",
                (version,),
            )
            rel = cur.fetchone()
            cur.execute(
                """
                SELECT task_id FROM dbr_meta.tasks
                WHERE jira_key = %s AND status <> 'REVERTED'
                """,
                (jira_key,),
            )
            task = cur.fetchone()
            if not rel or not task:
                console.print("[red]Релиз или задача не найдены.[/red]")
                raise typer.Exit(1)

            cur.execute(
                """
                SELECT COALESCE(MAX(execution_order), 0) + 1 AS next_ord
                FROM dbr_meta.release_tasks
                WHERE release_id = %s
                """,
                (rel["release_id"],),
            )
            next_ord = cur.fetchone()["next_ord"]
            cur.execute(
                """
                INSERT INTO dbr_meta.release_tasks
                    (release_id, task_id, execution_order)
                VALUES (%s, %s, %s)
                """,
                (rel["release_id"], task["task_id"], next_ord),
            )
            conn.commit()
            console.print(
                f"[green]Задача {jira_key} добавлена в релиз {version}.[/green]"
            )
        except Exception as e:
            conn.rollback()
            console.print(f"[bold red]Ошибка:[/bold red] {e}")
            raise typer.Exit(1)


@release_app.command("remove-task")
def release_remove_task(version: str, jira_key: str):
    """Удаляет задачу из DRAFT-релиза (сама задача остается REGISTERED)."""
    with get_conn() as conn, conn.cursor() as cur:
        try:
            cur.execute(
                """
                DELETE FROM dbr_meta.release_tasks rt
                USING dbr_meta.releases r, dbr_meta.tasks t
                WHERE rt.release_id = r.release_id
                  AND rt.task_id = t.task_id
                  AND r.version_tag = %s
                  AND t.jira_key = %s
                  AND t.status <> 'REVERTED'
                """,
                (version, jira_key),
            )
            conn.commit()
            console.print(
                f"[yellow]Задача {jira_key} исключена из релиза {version}. "
                f"При необходимости выполните task revert {jira_key}.[/yellow]"
            )
        except Exception as e:
            conn.rollback()
            console.print(f"[bold red]Ошибка:[/bold red] {e}")
            raise typer.Exit(1)

@release_app.command("build")
def release_build(
    version: str = typer.Argument(..., help="Тег версии релиза"),
    out_file: Path = typer.Option(
        Path("release.sql"), "--out", "-o", help="Итоговый SQL-файл"
    ),
):
    """Собирает итоговый SQL релиза (только секции @dbr-up: DDL + DML)."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT * FROM dbr_meta.v_release_build_plan
            WHERE version_tag = %s
            """,
            (version,),
        )
        rows = cur.fetchall()

    if not rows:
        console.print(f"[red]Релиз {version} пуст или не существует.[/red]")
        raise typer.Exit(1)

    header = (
        f"-- ==========================================\n"
        f"-- RELEASE: {version}\n"
        f"-- ==========================================\n"
    )
    chunks = [header]
    for r in rows:
        meta_line = (
            f"-- Task: {r['jira_key']} | File: {r['file_name']} "
            f"(patch #{r['patch_seq']}) | SHA256: {r['checksum']}\n"
        )
        chunks.append(f"{meta_line}{r['sql_content']}\n")

    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text("\n".join(chunks), encoding="utf-8")
    console.print(
        f"[bold green]Релиз {version} собран в файл: {out_file}[/bold green]"
    )


@release_app.command("set-status")
def release_set_status(version: str, status: str):
    """Меняет статус релиза: FROZEN, DEPLOYED или CANCELLED."""
    with get_conn() as conn, conn.cursor() as cur:
        try:
            cur.execute(
                """
                UPDATE dbr_meta.releases
                SET status = %s::dbr_meta.release_status
                WHERE version_tag = %s
                """,
                (status.upper(), version),
            )
            conn.commit()
            console.print(
                f"[green]Статус релиза {version} изменен на "
                f"{status.upper()}[/green]"
            )
        except Exception as e:
            conn.rollback()
            console.print(f"[bold red]Ошибка смены статуса:[/bold red] {e}")
            raise typer.Exit(1)

@app.command("status")
def show_status() -> None:
    """Показывает сводку по активным задачам, свободным задачам и релизам."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT t.jira_key, t.status, t.author, t.description,
                   COALESCE(r.version_tag, '— (свободна)') AS release_tag
            FROM dbr_meta.tasks t
            LEFT JOIN dbr_meta.release_tasks rt ON rt.task_id = t.task_id
            LEFT JOIN dbr_meta.releases r
              ON r.release_id = rt.release_id AND r.status <> 'CANCELLED'
            WHERE t.status <> 'REVERTED'
            ORDER BY t.task_id DESC
            """
        )
        tasks = cur.fetchall()

        cur.execute(
            """
            SELECT r.version_tag, r.status, r.created_by,
                   count(rt.task_id) AS tasks_count
            FROM dbr_meta.releases r
            LEFT JOIN dbr_meta.release_tasks rt ON rt.release_id = r.release_id
            GROUP BY r.release_id
            ORDER BY r.release_id DESC
            """
        )
        releases = cur.fetchall()

    t_tbl = Table(title="Активные задачи (кроме REVERTED)")
    t_tbl.add_column("Jira Key")
    t_tbl.add_column("Статус")
    t_tbl.add_column("Релиз")
    t_tbl.add_column("Автор")
    t_tbl.add_column("Описание")
    for t in tasks:
        t_tbl.add_row(
            t["jira_key"],
            t["status"],
            t["release_tag"],
            t["author"],
            t["description"] or "",
        )
    console.print(t_tbl)

    r_tbl = Table(title="Релизы")
    r_tbl.add_column("Версия")
    r_tbl.add_column("Статус")
    r_tbl.add_column("Задач", justify="right")
    r_tbl.add_column("Создал")
    for r in releases:
        r_tbl.add_row(
            r["version_tag"],
            r["status"],
            str(r["tasks_count"]),
            r["created_by"],
        )
    console.print(r_tbl)

@app.command("web")
def run_web_portal(
    host: str = typer.Option("127.0.0.1", "--host", "-h", help="Хост сервера"),
    port: int = typer.Option(8000, "--port", "-p", help="Порт сервера"),
) -> None:
    """Запускает веб-портал DBR (FastAPI + Uvicorn)."""
    import uvicorn

    console.print(
        f"[bold green]Запуск веб-портала DBR на http://{host}:{port}[/bold green]"
    )
    uvicorn.run("dbr_tool.web:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    app()
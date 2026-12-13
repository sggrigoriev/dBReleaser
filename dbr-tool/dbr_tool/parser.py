import re
from pathlib import Path
from collections import defaultdict
import pglast
from pglast import ast
from pglast.stream import RawStream


class OverloadedFunctionError(Exception):
    """Исключение при обнаружении функций с одинаковым именем и разными параметрами."""
    pass


DML_NODES = (
    ast.InsertStmt,
    ast.UpdateStmt,
    ast.DeleteStmt,
    ast.MergeStmt,
    ast.CopyStmt,
    ast.TruncateStmt,
    ast.CallStmt,
)


def sanitize_name(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]", "_", name)


def get_rel_name(range_var: ast.RangeVar) -> tuple[str, str]:
    schema = range_var.schemaname or "public"
    return schema, range_var.relname


def _extract_func_identity(stmt: ast.CreateFunctionStmt) -> tuple[str, str, str]:
    names = [n.sval for n in stmt.funcname]
    schema = names[0] if len(names) > 1 else "public"
    name = names[-1]

    params = []
    for p in (stmt.parameters or []):
        if isinstance(p, ast.FunctionParameter):
            p_type = RawStream()(p.argType) if p.argType else "unknown"
            p_name = f"{p.name} " if p.name else ""
            params.append(f"{p_name}{p_type}")
    sig = f"{schema}.{name}({', '.join(params)})"
    return schema, name, sig


def split_task_sections(file_content: str) -> tuple[str, str]:
    """Разделяет файл задачи по маркеру '-- @dbr-down' на (up_sql, down_sql)."""
    marker = "-- @dbr-down"
    if marker in file_content:
        up_part, down_part = file_content.split(marker, 1)
    else:
        up_part, down_part = file_content, ""

    up_part = up_part.replace("-- @dbr-up", "").strip()
    return up_part, down_part.strip()


def analyze_sql_composition(sql_text: str) -> dict:
    """Проверяет через AST наличие DDL и DML операторов в блоке SQL."""
    if not sql_text.strip():
        return {"has_ddl": False, "has_dml": False}

    parsed = pglast.parse_sql(sql_text)
    has_ddl, has_dml = False, False
    for raw_stmt in parsed:
        stmt = raw_stmt.stmt
        if isinstance(stmt, ast.TransactionStmt):
            continue
        if isinstance(stmt, DML_NODES):
            has_dml = True
        else:
            has_ddl = True
    return {"has_ddl": has_ddl, "has_dml": has_dml}


def split_ddl(dump_path: Path, out_dir: Path) -> list[dict]:
    """Распиливает первичный DDL-дамп по файлам с тегами -- @dbr-ref:."""
    raw_text = dump_path.read_text(encoding="utf-8")
    # Удаляем мета-команды psql (\restrict, \unrestrict, \connect и т.д.), которые добавляет pg_dump
    sql_text = "\n".join(
        line for line in raw_text.splitlines() if not line.lstrip().startswith("\\")
    )
    parsed = pglast.parse_sql(sql_text)

    objects_meta = {}
    refs_by_target = defaultdict(list)

    for raw_stmt in parsed:
        stmt = raw_stmt.stmt
        if isinstance(stmt, (ast.TransactionStmt, *DML_NODES)):
            continue
        stmt_sql = RawStream()(stmt) + ";\n"

        if isinstance(stmt, ast.CreateStmt):
            schema, name = get_rel_name(stmt.relation)
            rel_path = f"tables/{schema}.{sanitize_name(name)}.sql"
            target_file = out_dir / rel_path
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_text(stmt_sql, encoding="utf-8")

            objects_meta[(schema, name, "TABLE")] = {
                "schema_name": schema,
                "object_name": name,
                "object_type": "TABLE",
                "main_file": rel_path,
                "chunks": [{"type": "PRIMARY", "path": rel_path, "order": 1, "ref": None}],
            }

        elif isinstance(stmt, ast.ViewStmt):
            schema, name = get_rel_name(stmt.view)
            rel_path = f"views/{schema}.{sanitize_name(name)}.sql"
            target_file = out_dir / rel_path
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_text(stmt_sql, encoding="utf-8")

            objects_meta[(schema, name, "VIEW")] = {
                "schema_name": schema,
                "object_name": name,
                "object_type": "VIEW",
                "main_file": rel_path,
                "chunks": [{"type": "PRIMARY", "path": rel_path, "order": 1, "ref": None}],
            }

        elif isinstance(stmt, ast.CreateFunctionStmt):
            schema, name, sig = _extract_func_identity(stmt)
            key = (schema, name, "FUNCTION")
            if key in objects_meta:
                prev_sig = objects_meta[key]["_sig"]
                raise OverloadedFunctionError(
                    f"Обнаружены перегруженные функции с именем '{schema}.{name}':\n"
                    f"  1) {prev_sig}\n  2) {sig}\n"
                    f"Работа с функциями с одинаковым именем и разными параметрами запрещена."
                )

            rel_path = f"functions/{schema}.{sanitize_name(name)}.sql"
            target_file = out_dir / rel_path
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_text(stmt_sql, encoding="utf-8")

            objects_meta[key] = {
                "schema_name": schema,
                "object_name": name,
                "object_type": "FUNCTION",
                "main_file": rel_path,
                "_sig": sig,
                "chunks": [{"type": "PRIMARY", "path": rel_path, "order": 1, "ref": None}],
            }

        elif isinstance(stmt, ast.AlterTableStmt):
            schema, name = get_rel_name(stmt.relation)
            cmd = stmt.cmds[0]

            # Пропускаем служебные команды pg_dump (например, OWNER TO)
            if cmd.subtype == pglast.enums.AlterTableType.AT_ChangeOwner:
                continue

            con_name = None
            if getattr(cmd, "def_", None) is not None and getattr(cmd.def_, "conname", None):
                con_name = cmd.def_.conname

            if not con_name:
                con_name = f"alter_{abs(hash(stmt_sql)) % 100000}"

            s_tbl = sanitize_name(name)
            s_con = sanitize_name(con_name)
            rel_path = f"constraints/{schema}.{s_tbl}__{s_con}.sql"

            target_file = out_dir / rel_path
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_text(stmt_sql, encoding="utf-8")

            ref_tag = f"-- @dbr-ref: {rel_path}"
            if (rel_path, ref_tag) not in refs_by_target[(schema, name)]:
                refs_by_target[(schema, name)].append((rel_path, ref_tag))


        elif isinstance(stmt, ast.CreateTrigStmt):
            schema, name = get_rel_name(stmt.relation)
            trig_name = stmt.trigname
            rel_path = f"triggers/{schema}.{sanitize_name(name)}__{sanitize_name(trig_name)}.sql"
            target_file = out_dir / rel_path
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_text(stmt_sql, encoding="utf-8")

            ref_tag = f"-- @dbr-ref: {rel_path}"
            refs_by_target[(schema, name)].append((rel_path, ref_tag))

        elif isinstance(stmt, ast.IndexStmt):
            schema, name = get_rel_name(stmt.relation)
            idx_name = stmt.idxname or f"idx_{abs(hash(stmt_sql)) % 10000}"
            rel_path = f"indexes/{schema}.{sanitize_name(name)}__{sanitize_name(idx_name)}.sql"
            target_file = out_dir / rel_path
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_text(stmt_sql, encoding="utf-8")

            ref_tag = f"-- @dbr-ref: {rel_path}"
            refs_by_target[(schema, name)].append((rel_path, ref_tag))

    for (schema, name, obj_type), meta in objects_meta.items():
        if (schema, name) in refs_by_target:
            main_file_path = out_dir / meta["main_file"]
            with main_file_path.open("a", encoding="utf-8") as f:
                f.write("\n-- Вынесенные зависимости объекта:\n")
                for idx, (dep_path, ref_tag) in enumerate(refs_by_target[(schema, name)], start=2):
                    f.write(f"{ref_tag}\n")
                    meta["chunks"].append({
                        "type": "DEPENDENCY",
                        "path": dep_path,
                        "order": idx,
                        "ref": ref_tag,
                    })

    return list(objects_meta.values())


def assemble_object(main_file: Path, base_dir: Path) -> str:
    """Собирает полный DDL объекта из основного файла и всех ссылок @dbr-ref."""
    content = main_file.read_text(encoding="utf-8")
    parts = [content]

    for line in content.splitlines():
        match = re.match(r"^--\s*@dbr-ref:\s*(.+)$", line.strip())
        if match:
            ref_rel_path = match.group(1).strip()
            ref_file = base_dir / ref_rel_path
            if ref_file.exists():
                parts.append(f"\n-- >>> Включено из {ref_rel_path} >>>\n" + ref_file.read_text(encoding="utf-8"))

    return "\n".join(parts)


def _append_ref_to_table(out_dir: Path, schema: str, table_name: str, ref_rel_path: str):
    table_file = out_dir / f"tables/{schema}.{sanitize_name(table_name)}.sql"
    if not table_file.exists():
        return
    content = table_file.read_text(encoding="utf-8")
    ref_tag = f"-- @dbr-ref: {ref_rel_path}"
    if ref_tag in content:
        return
    with table_file.open("a", encoding="utf-8") as f:
        if "-- Вынесенные зависимости объекта:" not in content:
            f.write("\n-- Вынесенные зависимости объекта:\n")
        f.write(f"{ref_tag}\n")


def _remove_ref_from_table(out_dir: Path, schema: str, table_name: str, ref_rel_path: str):
    table_file = out_dir / f"tables/{schema}.{sanitize_name(table_name)}.sql"
    if not table_file.exists():
        return
    ref_tag = f"-- @dbr-ref: {ref_rel_path}"
    lines = table_file.read_text(encoding="utf-8").splitlines()
    new_lines = [line for line in lines if line.strip() != ref_tag]
    table_file.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def _apply_column_alter_to_table_file(table_file: Path, cmds: tuple) -> None:
    if not table_file.exists():
        return

    raw_text = table_file.read_text(encoding="utf-8")
    split_marker = "-- Вынесенные зависимости объекта:"
    if split_marker in raw_text:
        sql_part, refs_part = raw_text.split(split_marker, 1)
        refs_part = split_marker + refs_part
    else:
        sql_part, refs_part = raw_text, ""

    parsed = pglast.parse_sql(sql_part)
    create_stmt = parsed[0].stmt
    if not isinstance(create_stmt, ast.CreateStmt):
        return

    elts = list(create_stmt.tableElts or [])
    for cmd in cmds:
        sub = cmd.subtype

        if sub == pglast.enums.AlterTableType.AT_AddColumn:
            if isinstance(cmd.def_, ast.ColumnDef):
                col = cmd.def_.colname
                elts = [
                    e for e in elts
                    if not (isinstance(e, ast.ColumnDef) and e.colname == col)
                ]
                elts.append(cmd.def_)

        elif sub == pglast.enums.AlterTableType.AT_DropColumn:
            elts = [
                e for e in elts
                if not (isinstance(e, ast.ColumnDef) and e.colname == cmd.name)
            ]

        elif sub == pglast.enums.AlterTableType.AT_AlterColumnType:
            for e in elts:
                if isinstance(e, ast.ColumnDef) and e.colname == cmd.name:
                    if isinstance(cmd.def_, ast.ColumnDef):
                        e.typeName = cmd.def_.typeName

        elif sub == pglast.enums.AlterTableType.AT_ColumnDefault:
            for e in elts:
                if isinstance(e, ast.ColumnDef) and e.colname == cmd.name:
                    constrs = [
                        c for c in (e.constraints or [])
                        if not (
                            isinstance(c, ast.Constraint)
                            and c.contype == pglast.enums.ConstrType.CONSTR_DEFAULT
                        )
                    ]
                    if cmd.def_ is not None:
                        new_def = ast.Constraint(
                            contype=pglast.enums.ConstrType.CONSTR_DEFAULT,
                            raw_expr=cmd.def_,
                        )
                        constrs.append(new_def)
                    e.constraints = tuple(constrs)

        elif sub in (
            pglast.enums.AlterTableType.AT_SetNotNull,
            pglast.enums.AlterTableType.AT_DropNotNull,
        ):
            for e in elts:
                if isinstance(e, ast.ColumnDef) and e.colname == cmd.name:
                    constrs = [
                        c for c in (e.constraints or [])
                        if not (
                            isinstance(c, ast.Constraint)
                            and c.contype == pglast.enums.ConstrType.CONSTR_NOTNULL
                        )
                    ]
                    if sub == pglast.enums.AlterTableType.AT_SetNotNull:
                        nn = ast.Constraint(
                            contype=pglast.enums.ConstrType.CONSTR_NOTNULL
                        )
                        constrs.append(nn)
                    e.constraints = tuple(constrs)

    create_stmt.tableElts = tuple(elts)
    updated_sql = RawStream()(create_stmt) + ";\n"
    if refs_part:
        updated_sql += "\n" + refs_part.lstrip("\n")

    table_file.write_text(updated_sql, encoding="utf-8")


def apply_task_sql_to_objects(
    task_sql: str, out_dir: Path, dry_run: bool = False
) -> list[dict]:
    """Updates reference DDL files in objects/ from a task SQL script."""
    if not task_sql.strip():
        return []

    parsed = pglast.parse_sql(task_sql)
    changes = []

    for raw_stmt in parsed:
        stmt = raw_stmt.stmt
        if isinstance(stmt, (ast.TransactionStmt, ast.SelectStmt, *DML_NODES)):
            continue

        stmt_sql = RawStream()(stmt) + ";\n"

        if isinstance(stmt, ast.CreateStmt):
            schema, name = get_rel_name(stmt.relation)
            rel_path = f"tables/{schema}.{sanitize_name(name)}.sql"
            if not dry_run:
                target = out_dir / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(stmt_sql, encoding="utf-8")

            changes.append({
                "action": "UPSERT",
                "schema_name": schema,
                "object_name": name,
                "object_type": "TABLE",
                "main_file": rel_path,
                "chunks": [
                    {"type": "PRIMARY", "path": rel_path, "order": 1, "ref": None}
                ],
            })

        elif isinstance(stmt, ast.ViewStmt):
            schema, name = get_rel_name(stmt.view)
            rel_path = f"views/{schema}.{sanitize_name(name)}.sql"
            if not dry_run:
                target = out_dir / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(stmt_sql, encoding="utf-8")

            changes.append({
                "action": "UPSERT",
                "schema_name": schema,
                "object_name": name,
                "object_type": "VIEW",
                "main_file": rel_path,
                "chunks": [
                    {"type": "PRIMARY", "path": rel_path, "order": 1, "ref": None}
                ],
            })

        elif isinstance(stmt, ast.CreateFunctionStmt):
            schema, name, new_sig = _extract_func_identity(stmt)
            rel_path = f"functions/{schema}.{sanitize_name(name)}.sql"
            target_file = out_dir / rel_path

            has_dup_in_script = any(
                c["object_type"] == "FUNCTION"
                and c["schema_name"] == schema
                and c["object_name"] == name
                for c in changes
            )
            if has_dup_in_script:
                raise OverloadedFunctionError(
                    f"В одном скрипте определены несколько функций "
                    f"'{schema}.{name}' с разными параметрами ({new_sig})."
                )

            if target_file.exists():
                existing_sql = target_file.read_text(encoding="utf-8")
                existing_parsed = pglast.parse_sql(existing_sql)
                if existing_parsed:
                    first_stmt = existing_parsed[0].stmt
                    if isinstance(first_stmt, ast.CreateFunctionStmt):
                        _, _, old_sig = _extract_func_identity(first_stmt)
                        if old_sig != new_sig:
                            raise OverloadedFunctionError(
                                f"Конфликт перегрузки функции '{schema}.{name}'!\n"
                                f"  В эталоне уже есть: {old_sig}\n"
                                f"  В задаче передана:  {new_sig}\n"
                                f"DBR отказывается работать с одноименными "
                                f"функциями с разными параметрами."
                            )

            if not dry_run:
                target_file.parent.mkdir(parents=True, exist_ok=True)
                target_file.write_text(stmt_sql, encoding="utf-8")

            changes.append({
                "action": "UPSERT",
                "schema_name": schema,
                "object_name": name,
                "object_type": "FUNCTION",
                "main_file": rel_path,
                "chunks": [
                    {"type": "PRIMARY", "path": rel_path, "order": 1, "ref": None}
                ],
            })

        elif isinstance(stmt, ast.IndexStmt):
            schema, table_name = get_rel_name(stmt.relation)
            idx_name = stmt.idxname or f"idx_{abs(hash(stmt_sql)) % 10000}"
            s_tbl = sanitize_name(table_name)
            s_idx = sanitize_name(idx_name)
            rel_path = f"indexes/{schema}.{s_tbl}__{s_idx}.sql"

            if not dry_run:
                target = out_dir / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(stmt_sql, encoding="utf-8")
                _append_ref_to_table(out_dir, schema, table_name, rel_path)

            changes.append({
                "action": "ADD_CHUNK",
                "schema_name": schema,
                "object_name": table_name,
                "object_type": "TABLE",
                "chunk": {
                    "type": "DEPENDENCY",
                    "path": rel_path,
                    "ref": f"-- @dbr-ref: {rel_path}",
                },
            })

        elif isinstance(stmt, ast.CreateTrigStmt):
            schema, table_name = get_rel_name(stmt.relation)
            trig_name = stmt.trigname
            s_tbl = sanitize_name(table_name)
            s_trg = sanitize_name(trig_name)
            rel_path = f"triggers/{schema}.{s_tbl}__{s_trg}.sql"

            if not dry_run:
                target = out_dir / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(stmt_sql, encoding="utf-8")
                _append_ref_to_table(out_dir, schema, table_name, rel_path)

            changes.append({
                "action": "ADD_CHUNK",
                "schema_name": schema,
                "object_name": table_name,
                "object_type": "TABLE",
                "chunk": {
                    "type": "DEPENDENCY",
                    "path": rel_path,
                    "ref": f"-- @dbr-ref: {rel_path}",
                },
            })

        elif isinstance(stmt, ast.AlterTableStmt):
            schema, table_name = get_rel_name(stmt.relation)
            table_file = out_dir / f"tables/{schema}.{sanitize_name(table_name)}.sql"
            col_cmds = []

            for cmd in stmt.cmds:
                is_add_con = (
                    cmd.subtype == pglast.enums.AlterTableType.AT_AddConstraint
                    and isinstance(cmd.def_, ast.Constraint)
                )
                if is_add_con:
                    con_name = cmd.def_.conname or f"con_{abs(hash(stmt_sql)) % 10000}"
                    s_tbl = sanitize_name(table_name)
                    s_con = sanitize_name(con_name)
                    rel_path = f"constraints/{schema}.{s_tbl}__{s_con}.sql"

                    if not dry_run:
                        target = out_dir / rel_path
                        target.parent.mkdir(parents=True, exist_ok=True)
                        single_alter = ast.AlterTableStmt(
                            relation=stmt.relation,
                            cmds=(cmd,),
                            objtype=stmt.objtype,
                        )
                        target.write_text(
                            RawStream()(single_alter) + ";\n",
                            encoding="utf-8",
                        )
                        _append_ref_to_table(out_dir, schema, table_name, rel_path)

                    changes.append({
                        "action": "ADD_CHUNK",
                        "schema_name": schema,
                        "object_name": table_name,
                        "object_type": "TABLE",
                        "chunk": {
                            "type": "DEPENDENCY",
                            "path": rel_path,
                            "ref": f"-- @dbr-ref: {rel_path}",
                        },
                    })

                elif cmd.subtype == pglast.enums.AlterTableType.AT_DropConstraint:
                    con_name = cmd.name
                    s_tbl = sanitize_name(table_name)
                    s_con = sanitize_name(con_name)
                    rel_path = f"constraints/{schema}.{s_tbl}__{s_con}.sql"

                    if not dry_run:
                        target = out_dir / rel_path
                        if target.exists():
                            target.unlink()
                        _remove_ref_from_table(out_dir, schema, table_name, rel_path)

                    changes.append({
                        "action": "DROP_CHUNK",
                        "schema_name": schema,
                        "object_name": table_name,
                        "object_type": "TABLE",
                        "path": rel_path,
                    })

                else:
                    col_cmds.append(cmd)

            if col_cmds:
                if not dry_run:
                    _apply_column_alter_to_table_file(table_file, tuple(col_cmds))
                changes.append({
                    "action": "ALTER_TABLE",
                    "schema_name": schema,
                    "object_name": table_name,
                    "object_type": "TABLE",
                })

        elif isinstance(stmt, ast.DropStmt):
            for obj in stmt.objects:
                if not isinstance(obj, tuple):
                    continue

                names = [n.sval for n in obj]
                schema = names[0] if len(names) > 1 else "public"
                name = names[-1]

                if stmt.removeType == pglast.enums.ObjectType.OBJECT_TABLE:
                    if not dry_run:
                        main_f = out_dir / f"tables/{schema}.{sanitize_name(name)}.sql"
                        if main_f.exists():
                            main_f.unlink()
                    changes.append({
                        "action": "DROP",
                        "schema_name": schema,
                        "object_name": name,
                        "object_type": "TABLE",
                    })

                elif stmt.removeType == pglast.enums.ObjectType.OBJECT_VIEW:
                    if not dry_run:
                        main_f = out_dir / f"views/{schema}.{sanitize_name(name)}.sql"
                        if main_f.exists():
                            main_f.unlink()
                    changes.append({
                        "action": "DROP",
                        "schema_name": schema,
                        "object_name": name,
                        "object_type": "VIEW",
                    })

                elif stmt.removeType in (
                    pglast.enums.ObjectType.OBJECT_FUNCTION,
                    pglast.enums.ObjectType.OBJECT_PROCEDURE,
                ):
                    if not dry_run:
                        main_f = out_dir / f"functions/{schema}.{sanitize_name(name)}.sql"
                        if main_f.exists():
                            main_f.unlink()
                    changes.append({
                        "action": "DROP",
                        "schema_name": schema,
                        "object_name": name,
                        "object_type": "FUNCTION",
                    })

                elif stmt.removeType == pglast.enums.ObjectType.OBJECT_INDEX:
                    indexes_dir = out_dir / "indexes"
                    if indexes_dir.exists():
                        pattern = f"{schema}.*__{sanitize_name(name)}.sql"
                        for f in indexes_dir.glob(pattern):
                            table_part = f.name.split("__")[0].split(".", 1)[1]
                            rel_path = f"indexes/{f.name}"
                            if not dry_run:
                                f.unlink()
                                _remove_ref_from_table(
                                    out_dir, schema, table_part, rel_path
                                )
                            changes.append({
                                "action": "DROP_CHUNK",
                                "schema_name": schema,
                                "object_name": table_part,
                                "object_type": "TABLE",
                                "path": rel_path,
                            })

    return changes
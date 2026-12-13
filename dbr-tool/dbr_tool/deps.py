import pglast
from pglast import ast

from collections import defaultdict, deque
from pathlib import Path

def build_full_schema_sql(cur, objects_dir: Path) -> str:
    """
    Assembles a complete, dependency-ordered DDL script for a fresh database:
      1. Creates schemas.
      2. Creates PRIMARY object bodies in topological dependency order
         (so CHECK functions exist before tables, tables exist before views/procs).
      3. Applies DEPENDENCY chunks (FK constraints, triggers, indexes) last
         to safely resolve circular references.
    """
    cur.execute(
        """
        SELECT object_id, schema_name, object_name, object_type, main_file
        FROM dbr_meta.objects
        ORDER BY object_id
        """
    )
    objects = {row["object_id"]: row for row in cur.fetchall()}

    cur.execute(
        """
        SELECT object_id, chunk_type, file_path, load_order
        FROM dbr_meta.object_chunks
        ORDER BY object_id, load_order
        """
    )
    chunks_by_obj = defaultdict(list)
    for ch in cur.fetchall():
        chunks_by_obj[ch["object_id"]].append(ch)

    cur.execute(
        """
        SELECT object_id, depends_on_id, dependency_type
        FROM dbr_meta.object_dependencies
        """
    )
    raw_deps = cur.fetchall()

    # Build directed graph: prereq_id -> set of dependent_ids
    # Note: TRIGGER_FUNC is deferred to step 3 (triggers are DEPENDENCY chunks),
    # so we exclude TRIGGER_FUNC from primary body ordering to avoid table<->func cycles.
    adj: dict[int, set[int]] = defaultdict(set)
    in_degree: dict[int, int] = {oid: 0 for oid in objects}

    for dep in raw_deps:
        src = dep["object_id"]
        dst = dep["depends_on_id"]
        if dep["dependency_type"] == "TRIGGER_FUNC":
            continue
        if src in objects and dst in objects and src != dst:
            if src not in adj[dst]:
                adj[dst].add(src)
                in_degree[src] += 1

    # Kahn's topological sort
    queue = deque(sorted(oid for oid, deg in in_degree.items() if deg == 0))
    ordered_ids: list[int] = []

    while queue:
        curr = queue.popleft()
        ordered_ids.append(curr)
        for nxt in sorted(adj[curr]):
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    # Append any remaining cyclic nodes deterministically
    if len(ordered_ids) < len(objects):
        seen = set(ordered_ids)
        for oid in sorted(objects):
            if oid not in seen:
                ordered_ids.append(oid)

    schemas = sorted({o["schema_name"] for o in objects.values() if o["schema_name"] != "public"})
    lines = [
        "-- ============================================================================",
        "-- FULL SCHEMA DEPLOYMENT SCRIPT (Topologically Ordered by DBR)",
        "-- ============================================================================\n",
        "BEGIN;\n",
    ]

    for sch in schemas:
        lines.append(f"CREATE SCHEMA IF NOT EXISTS {sch};")
    if schemas:
        lines.append("")

    # Phase 1: PRIMARY object definitions in topological order
    lines.append("-- ----------------------------------------------------------------------------")
    lines.append("-- PHASE 1: Primary Objects (Functions, Tables, Views)")
    lines.append("-- ----------------------------------------------------------------------------\n")

    deferred_chunks: list[tuple[dict, dict]] = []

    for oid in ordered_ids:
        obj = objects[oid]
        for ch in chunks_by_obj[oid]:
            if ch["chunk_type"] == "PRIMARY":
                fpath = objects_dir / ch["file_path"]
                if fpath.exists():
                    raw_sql = fpath.read_text(encoding="utf-8")
                    # Strip @dbr-ref footer comments from clean output
                    clean_lines = [
                        ln for ln in raw_sql.splitlines()
                        if not ln.strip().startswith("-- @dbr-ref:")
                        and ln.strip() != "-- Вынесенные зависимости объекта:"
                    ]
                    lines.append(
                        f"-- Object: {obj['schema_name']}.{obj['object_name']} ({obj['object_type']})"
                    )
                    lines.append("\n".join(clean_lines).strip() + "\n")
            else:
                deferred_chunks.append((obj, ch))

    # Phase 2: DEPENDENCY chunks (FKs, Indexes, Triggers)
    lines.append("-- ----------------------------------------------------------------------------")
    lines.append("-- PHASE 2: Constraints, Indexes, and Triggers")
    lines.append("-- ----------------------------------------------------------------------------\n")

    for obj, ch in deferred_chunks:
        fpath = objects_dir / ch["file_path"]
        if fpath.exists():
            lines.append(f"-- Dependency for {obj['schema_name']}.{obj['object_name']}: {ch['file_path']}")
            lines.append(fpath.read_text(encoding="utf-8").strip() + "\n")

    lines.append("COMMIT;\n")
    return "\n".join(lines)


SQL_BUILTIN_FUNCS = {
    "coalesce", "nullif", "greatest", "least", "now", "current_timestamp",
    "current_date", "current_user", "session_user", "count", "sum", "avg",
    "min", "max", "lower", "upper", "trim", "btrim", "ltrim", "rtrim",
    "substr", "substring", "length", "replace", "concat", "concat_ws",
    "format", "raise", "perform", "execute", "cast", "extract", "date_part",
    "date_trunc", "to_char", "to_date", "to_timestamp", "jsonb_build_object",
    "jsonb_agg", "array_agg", "unnest", "exists", "gen_random_uuid",
}


def _walk_ast_node(node, found_tables: set, found_funcs: set) -> None:
    """Recursively walks any pglast AST node to collect RangeVar and FuncCall."""
    if node is None:
        return

    if isinstance(node, (list, tuple)):
        for item in node:
            _walk_ast_node(item, found_tables, found_funcs)
        return

    if not isinstance(node, ast.Node):
        return

    if isinstance(node, ast.RangeVar):
        if node.relname:
            schema = node.schemaname or "public"
            found_tables.add((schema, node.relname))

    elif isinstance(node, ast.FuncCall):
        if node.funcname:
            names = [n.sval for n in node.funcname if hasattr(n, "sval")]
            if names:
                schema = names[0] if len(names) > 1 else "public"
                fname = names[-1].lower()
                if fname not in SQL_BUILTIN_FUNCS:
                    found_funcs.add((schema, names[-1]))

    elif isinstance(node, ast.CallStmt):
        if node.funccall and node.funccall.funcname:
            names = [
                n.sval for n in node.funccall.funcname if hasattr(n, "sval")
            ]
            if names:
                schema = names[0] if len(names) > 1 else "public"
                found_funcs.add((schema, names[-1]))

    for attr in node:
        val = getattr(node, attr)
        if isinstance(val, (ast.Node, list, tuple)):
            _walk_ast_node(val, found_tables, found_funcs)


def _walk_plpgsql_dict(obj, sql_snippets: list[str]) -> None:
    """Extracts embedded SQL expressions and queries from parse_plpgsql JSON."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "query" and isinstance(v, str):
                sql_snippets.append(v)
            elif k == "expr" and isinstance(v, dict) and "PLpgSQL_expr" in v:
                q = v["PLpgSQL_expr"].get("query")
                if isinstance(q, str):
                    sql_snippets.append(q)
            else:
                _walk_plpgsql_dict(v, sql_snippets)
    elif isinstance(obj, list):
        for item in obj:
            _walk_plpgsql_dict(item, sql_snippets)


def extract_plpgsql_body_deps(func_ddl: str) -> list[dict]:
    """
    Parses a CREATE FUNCTION/PROCEDURE DDL using pglast.parse_plpgsql
    to find tables used (USES_TABLE) and routines called (CALLS_FUNC).
    """
    found_tables: set[tuple[str, str]] = set()
    found_funcs: set[tuple[str, str]] = set()

    try:
        pl_tree = pglast.parse_plpgsql(func_ddl)
    except Exception:
        # Fallback for LANGUAGE sql functions (handled as standard SQL AST)
        try:
            parsed = pglast.parse_sql(func_ddl)
            _walk_ast_node(parsed, found_tables, found_funcs)
        except Exception:
            return []
    else:
        snippets: list[str] = []
        _walk_plpgsql_dict(pl_tree, snippets)
        for snip in snippets:
            clean = snip.strip()
            # PL/pgSQL expressions often lack SELECT prefix
            candidates = [clean, f"SELECT {clean}"]
            for cand in candidates:
                try:
                    parsed = pglast.parse_sql(cand)
                    _walk_ast_node(parsed, found_tables, found_funcs)
                    break
                except Exception:
                    continue

    results = []
    for schema, tbl in sorted(found_tables):
        results.append({
            "target_schema": schema,
            "target_name": tbl,
            "target_type": "TABLE",
            "dep_type": "USES_TABLE",
        })

    for schema, fn in sorted(found_funcs):
        results.append({
            "target_schema": schema,
            "target_name": fn,
            "target_type": "FUNCTION",
            "dep_type": "CALLS_FUNC",
        })

    return results


def fetch_pg_catalog_deps(cur) -> list[dict]:
    """
    Queries PostgreSQL system catalogs for structural dependencies:
      - TRIGGER_FUNC: Table -> Trigger Function
      - CHECK_FUNC: Table -> Function used in CHECK constraint
      - USES_TABLE / CALLS_FUNC: Views and LANGUAGE sql functions via pg_depend
    """
    deps = []

    # 1. Trigger functions attached to tables
    cur.execute(
        """
        SELECT DISTINCT
            ns_tbl.nspname AS src_schema,
            tbl.relname    AS src_name,
            'TABLE'        AS src_type,
            ns_fn.nspname  AS dst_schema,
            fn.proname     AS dst_name,
            'FUNCTION'     AS dst_type,
            'TRIGGER_FUNC' AS dep_type
        FROM pg_trigger trg
        JOIN pg_class tbl ON tbl.oid = trg.tgrelid
        JOIN pg_namespace ns_tbl ON ns_tbl.oid = tbl.relnamespace
        JOIN pg_proc fn ON fn.oid = trg.tgfoid
        JOIN pg_namespace ns_fn ON ns_fn.oid = fn.pronamespace
        WHERE NOT trg.tgisinternal
          AND ns_tbl.nspname NOT IN ('pg_catalog', 'information_schema', 'dbr_meta')
        """
    )
    deps.extend(cur.fetchall())

    # 2. Functions invoked inside table CHECK constraints
    cur.execute(
        """
        SELECT DISTINCT
            ns_tbl.nspname AS src_schema,
            tbl.relname    AS src_name,
            'TABLE'        AS src_type,
            ns_fn.nspname  AS dst_schema,
            fn.proname     AS dst_name,
            'FUNCTION'     AS dst_type,
            'CHECK_FUNC'   AS dep_type
        FROM pg_constraint con
        JOIN pg_class tbl ON tbl.oid = con.conrelid
        JOIN pg_namespace ns_tbl ON ns_tbl.oid = tbl.relnamespace
        JOIN pg_depend dep ON dep.objid = con.oid
        JOIN pg_proc fn ON fn.oid = dep.refobjid
        JOIN pg_namespace ns_fn ON ns_fn.oid = fn.pronamespace
        WHERE con.contype = 'c'
          AND dep.refclassid = 'pg_proc'::regclass
          AND ns_tbl.nspname NOT IN ('pg_catalog', 'information_schema', 'dbr_meta')
        """
    )
    deps.extend(cur.fetchall())

    # 3. View & SQL-function dependencies tracked natively by pg_depend
    cur.execute(
        """
        SELECT DISTINCT
            ns_src.nspname AS src_schema,
            c_src.relname  AS src_name,
            'VIEW'         AS src_type,
            ns_dst.nspname AS dst_schema,
            c_dst.relname  AS dst_name,
            CASE c_dst.relkind WHEN 'v' THEN 'VIEW' ELSE 'TABLE' END AS dst_type,
            'USES_TABLE'   AS dep_type
        FROM pg_rewrite rw
        JOIN pg_class c_src ON c_src.oid = rw.ev_class
        JOIN pg_namespace ns_src ON ns_src.oid = c_src.relnamespace
        JOIN pg_depend dep ON dep.objid = rw.oid
        JOIN pg_class c_dst ON c_dst.oid = dep.refobjid
        JOIN pg_namespace ns_dst ON ns_dst.oid = c_dst.relnamespace
        WHERE c_src.relkind = 'v'
          AND c_dst.relkind IN ('r', 'p', 'v')
          AND c_src.oid <> c_dst.oid
          AND ns_src.nspname NOT IN ('pg_catalog', 'information_schema', 'dbr_meta')
        """
    )
    deps.extend(cur.fetchall())

    return deps



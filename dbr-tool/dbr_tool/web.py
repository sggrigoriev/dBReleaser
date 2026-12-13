import os
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse
import psycopg
from psycopg.rows import dict_row

from .deps import build_full_schema_sql
from .parser import assemble_object

app = FastAPI(title="DBR Portal — Database Release & Registry")

DB_DSN = os.getenv(
    "DBR_DSN", "postgresql://postgres:postgres@localhost:5432/dev_db"
)
REPO_DIR = Path(os.getenv("DBR_REPO_DIR", "./db_repo"))


def _get_conn():
    dsn = os.getenv("DBR_DSN", DB_DSN)
    return psycopg.connect(dsn, row_factory=dict_row)


def _get_repo_dir() -> Path:
    return Path(os.getenv("DBR_REPO_DIR", str(REPO_DIR)))


@app.get("/api/tasks")
def api_list_tasks():
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT t.task_id, t.jira_key, t.jira_url, t.description,
                   t.author, t.status, t.created_at, t.registered_at,
                   COALESCE(r.version_tag, '') AS release_tag
            FROM dbr_meta.tasks t
            LEFT JOIN dbr_meta.release_tasks rt ON rt.task_id = t.task_id
            LEFT JOIN dbr_meta.releases r
              ON r.release_id = rt.release_id AND r.status <> 'CANCELLED'
            ORDER BY t.task_id DESC
            """
        )
        return cur.fetchall()


@app.get("/api/releases")
def api_list_releases():
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT r.release_id, r.version_tag, r.status, r.created_by,
                   r.created_at, r.frozen_at, r.deployed_at,
                   count(rt.task_id) AS tasks_count
            FROM dbr_meta.releases r
            LEFT JOIN dbr_meta.release_tasks rt ON rt.release_id = r.release_id
            GROUP BY r.release_id
            ORDER BY r.release_id DESC
            """
        )
        return cur.fetchall()


@app.get("/api/releases/{version}/sql", response_class=PlainTextResponse)
def api_release_sql(version: str):
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT * FROM dbr_meta.v_release_build_plan
            WHERE version_tag = %s
            """,
            (version,),
        )
        rows = cur.fetchall()

    if not rows:
        raise HTTPException(status_code=404, detail="Release not found or empty")

    chunks = [f"-- RELEASE: {version}\n"]
    for r in rows:
        chunks.append(
            f"-- Task: {r['jira_key']} | {r['file_name']} (patch #{r['patch_seq']})\n"
            f"{r['sql_content']}\n"
        )
    return "\n".join(chunks)


@app.get("/api/objects")
def api_list_objects():
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT object_id, schema_name, object_name, object_type,
                   main_file, updated_at
            FROM dbr_meta.objects
            ORDER BY schema_name, object_type, object_name
            """
        )
        return cur.fetchall()


@app.get("/api/objects/{object_id}")
def api_object_details(object_id: int):
    repo_dir = _get_repo_dir()
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM dbr_meta.objects WHERE object_id = %s",
            (object_id,),
        )
        obj = cur.fetchone()
        if not obj:
            raise HTTPException(status_code=404, detail="Object not found")

        cur.execute(
            """
            SELECT d.dependency_type, o.object_id, o.object_type,
                   o.schema_name || '.' || o.object_name AS full_name
            FROM dbr_meta.object_dependencies d
            JOIN dbr_meta.objects o ON o.object_id = d.depends_on_id
            WHERE d.object_id = %s
            ORDER BY d.dependency_type, full_name
            """,
            (object_id,),
        )
        outgoing = cur.fetchall()

        cur.execute(
            """
            SELECT d.dependency_type, o.object_id, o.object_type,
                   o.schema_name || '.' || o.object_name AS full_name
            FROM dbr_meta.object_dependencies d
            JOIN dbr_meta.objects o ON o.object_id = d.object_id
            WHERE d.depends_on_id = %s
            ORDER BY d.dependency_type, full_name
            """,
            (object_id,),
        )
        incoming = cur.fetchall()

    main_path = repo_dir / "objects" / obj["main_file"]
    full_ddl = (
        assemble_object(main_path, repo_dir / "objects")
        if main_path.exists()
        else "-- DDL file not found on disk"
    )

    return {
        "object": obj,
        "outgoing_deps": outgoing,
        "incoming_deps": incoming,
        "full_ddl": full_ddl,
    }


@app.get("/api/full-schema.sql", response_class=PlainTextResponse)
def api_full_schema():
    repo_dir = _get_repo_dir()
    with _get_conn() as conn, conn.cursor() as cur:
        return build_full_schema_sql(cur, repo_dir / "objects")


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>DBR Portal</title>
<style>
  body { font-family: system-ui, sans-serif; margin: 0; background: #f4f6f8; color: #1f2937; }
  header { background: #1e293b; color: #fff; padding: 14px 24px; display: flex; justify-content: space-between; align-items: center; }
  header h1 { margin: 0; font-size: 18px; }
  .btn { background: #2563eb; color: #fff; border: none; padding: 7px 14px; border-radius: 5px; cursor: pointer; text-decoration: none; font-size: 13px; }
  .tabs { display: flex; gap: 8px; padding: 16px 24px 0; border-bottom: 1px solid #cbd5e1; background: #fff; }
  .tab { padding: 10px 16px; cursor: pointer; border-bottom: 2px solid transparent; font-weight: 500; }
  .tab.active { border-bottom-color: #2563eb; color: #2563eb; }
  .container { padding: 20px 24px; max-width: 1200px; margin: 0 auto; }
  .panel { display: none; }
  .panel.active { display: block; }
  table { width: 100%; border-collapse: collapse; background: #fff; border-radius: 6px; overflow: hidden; box-shadow: 0 1px 3px rgba(0,0,0,0.08); }
  th, td { padding: 10px 14px; text-align: left; border-bottom: 1px solid #e2e8f0; font-size: 14px; }
  th { background: #f8fafc; font-weight: 600; color: #475569; }
  .badge { padding: 2px 8px; border-radius: 12px; font-size: 12px; font-weight: 600; background: #e2e8f0; }
  .badge.REGISTERED, .badge.DEPLOYED { background: #dcfce7; color: #166534; }
  .badge.TESTING, .badge.FROZEN { background: #fef9c3; color: #854d0e; }
  .badge.REVERTED, .badge.CANCELLED { background: #fee2e2; color: #991b1b; }
  pre { background: #0f172a; color: #e2e8f0; padding: 14px; border-radius: 6px; overflow-x: auto; font-size: 13px; }
  .split { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; }
</style>
</head>
<body>
<header>
  <h1>DBR — Database Release &amp; Registry</h1>
  <a class="btn" href="/api/full-schema.sql" target="_blank">Скачать Full Schema DDL</a>
</header>
<div class="tabs">
  <div class="tab active" onclick="switchTab('tasks', this)">Задачи</div>
  <div class="tab" onclick="switchTab('releases', this)">Релизы</div>
  <div class="tab" onclick="switchTab('objects', this)">Объекты и Зависимости</div>
</div>
<div class="container">
  <div id="panel-tasks" class="panel active">
    <table><thead><tr><th>Jira</th><th>Статус</th><th>Релиз</th><th>Автор</th><th>Описание</th></tr></thead>
    <tbody id="tbl-tasks"></tbody></table>
  </div>
  <div id="panel-releases" class="panel">
    <table><thead><tr><th>Версия</th><th>Статус</th><th>Задач</th><th>Создал</th><th>Действия</th></tr></thead>
    <tbody id="tbl-releases"></tbody></table>
  </div>
  <div id="panel-objects" class="panel">
    <div class="split">
      <div>
        <table><thead><tr><th>Схема.Имя</th><th>Тип</th><th></th></tr></thead>
        <tbody id="tbl-objects"></tbody></table>
      </div>
      <div id="obj-detail" style="background:#fff;padding:16px;border-radius:6px;box-shadow:0 1px 3px rgba(0,0,0,0.08);">
        <em>Выберите объект слева для просмотра зависимостей и полного DDL</em>
      </div>
    </div>
  </div>
</div>
<script>
function switchTab(name, el) {
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
  el.classList.add('active');
  document.getElementById('panel-' + name).classList.add('active');
}
async function loadAll() {
  const tasks = await (await fetch('/api/tasks')).json();
  document.getElementById('tbl-tasks').innerHTML = tasks.map(t => `
    <tr>
      <td><a href="${t.jira_url}" target="_blank">${t.jira_key}</a></td>
      <td><span class="badge ${t.status}">${t.status}</span></td>
      <td>${t.release_tag || '—'}</td>
      <td>${t.author}</td>
      <td>${t.description || ''}</td>
    </tr>`).join('');

  const rels = await (await fetch('/api/releases')).json();
  document.getElementById('tbl-releases').innerHTML = rels.map(r => `
    <tr>
      <td><strong>${r.version_tag}</strong></td>
      <td><span class="badge ${r.status}">${r.status}</span></td>
      <td>${r.tasks_count}</td>
      <td>${r.created_by}</td>
      <td><a class="btn" href="/api/releases/${r.version_tag}/sql" target="_blank">SQL релиза</a></td>
    </tr>`).join('');

  const objs = await (await fetch('/api/objects')).json();
  document.getElementById('tbl-objects').innerHTML = objs.map(o => `
    <tr>
      <td>${o.schema_name}.${o.object_name}</td>
      <td>${o.object_type}</td>
      <td><button class="btn" onclick="inspectObj(${o.object_id})">Открыть</button></td>
    </tr>`).join('');
}
async function inspectObj(id) {
  const d = await (await fetch('/api/objects/' + id)).json();
  const outList = d.outgoing_deps
    .map(x => `<li><b>${x.dependency_type}</b> &rarr; ${x.full_name} (${x.object_type})</li>`)
    .join('') || '<li>Нет</li>';
  const inList = d.incoming_deps
    .map(x => `<li><b>${x.dependency_type}</b> &larr; ${x.full_name} (${x.object_type})</li>`)
    .join('') || '<li>Нет</li>';
  const safeDdl = d.full_ddl
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
  document.getElementById('obj-detail').innerHTML = `
    <h3 style="margin-top:0">${d.object.schema_name}.${d.object.object_name} (${d.object.object_type})</h3>
    <p><strong>Зависит от:</strong></p>
    <ul>${outList}</ul>
    <p><strong>От него зависят:</strong></p>
    <ul>${inList}</ul>
    <p><strong>Полный DDL (со ссылками @dbr-ref):</strong></p>
    <pre>${safeDdl}</pre>`;
}
loadAll();
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return DASHBOARD_HTML

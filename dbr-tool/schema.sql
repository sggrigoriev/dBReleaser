CREATE SCHEMA IF NOT EXISTS dbr_meta;

-- 1. Статусы и типы
DO $$ BEGIN
    CREATE TYPE dbr_meta.task_status AS ENUM ('DRAFT', 'TESTING', 'REGISTERED', 'REVERTED');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE dbr_meta.release_status AS ENUM ('DRAFT', 'FROZEN', 'DEPLOYED', 'CANCELLED');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE dbr_meta.chunk_type AS ENUM ('PRIMARY', 'DEPENDENCY');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- 2. Реестр объектов и граф DDL
CREATE TABLE IF NOT EXISTS dbr_meta.objects (
    object_id     BIGSERIAL PRIMARY KEY,
    schema_name   TEXT NOT NULL,
    object_name   TEXT NOT NULL,
    object_type   TEXT NOT NULL,
    main_file     TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_object_identity UNIQUE (schema_name, object_name, object_type)
);

CREATE TABLE IF NOT EXISTS dbr_meta.object_chunks (
    chunk_id      BIGSERIAL PRIMARY KEY,
    object_id     BIGINT NOT NULL REFERENCES dbr_meta.objects(object_id) ON DELETE CASCADE,
    chunk_type    dbr_meta.chunk_type NOT NULL,
    file_path     TEXT NOT NULL,
    load_order    INT NOT NULL DEFAULT 1,
    ref_comment   TEXT,
    CONSTRAINT uq_object_chunk_file UNIQUE (object_id, file_path)
);

-- 3. Задачи и скрипты (с поддержкой @dbr-up и @dbr-down)
CREATE TABLE IF NOT EXISTS dbr_meta.tasks (
    task_id           BIGSERIAL PRIMARY KEY,
    jira_key          TEXT NOT NULL,
    jira_url          TEXT NOT NULL,
    description       TEXT,
    author            TEXT NOT NULL DEFAULT current_user,
    status            dbr_meta.task_status NOT NULL DEFAULT 'DRAFT',
    revert_sql        TEXT,
    replaces_task_id  BIGINT REFERENCES dbr_meta.tasks(task_id),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    registered_at     TIMESTAMPTZ,
    CONSTRAINT chk_revert_has_sql CHECK (status <> 'REVERTED' OR revert_sql IS NOT NULL)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_active_jira_key 
    ON dbr_meta.tasks (jira_key) WHERE status <> 'REVERTED';

CREATE TABLE IF NOT EXISTS dbr_meta.task_scripts (
    script_id        BIGSERIAL PRIMARY KEY,
    task_id          BIGINT NOT NULL REFERENCES dbr_meta.tasks(task_id) ON DELETE CASCADE,
    seq_num          INT NOT NULL DEFAULT 1,
    file_name        TEXT NOT NULL,
    sql_content      TEXT NOT NULL, -- Секция @dbr-up (идет в релиз)
    down_sql_content TEXT,          -- Секция @dbr-down (выполняется при task revert)
    checksum         TEXT NOT NULL,
    applied_at       TIMESTAMPTZ,
    CONSTRAINT uq_task_script_seq UNIQUE (task_id, seq_num)
);

CREATE TABLE IF NOT EXISTS dbr_meta.task_object_links (
    task_id       BIGINT NOT NULL REFERENCES dbr_meta.tasks(task_id) ON DELETE CASCADE,
    object_id     BIGINT NOT NULL REFERENCES dbr_meta.objects(object_id) ON DELETE CASCADE,
    action_type   TEXT NOT NULL,
    PRIMARY KEY (task_id, object_id)
);

CREATE TABLE IF NOT EXISTS dbr_meta.object_dependencies (
    dep_id           BIGSERIAL PRIMARY KEY,
    object_id        BIGINT NOT NULL
        REFERENCES dbr_meta.objects(object_id) ON DELETE CASCADE,
    depends_on_id    BIGINT NOT NULL
        REFERENCES dbr_meta.objects(object_id) ON DELETE RESTRICT,
    dependency_type  TEXT NOT NULL,
    CONSTRAINT uq_object_dep
        UNIQUE (object_id, depends_on_id, dependency_type)
);

COMMENT ON TABLE dbr_meta.object_dependencies IS
    'Граф зависимостей: USES_TABLE, CALLS_FUNC, TRIGGER_FUNC, CHECK_FUNC';


-- 4. Релизы
CREATE TABLE IF NOT EXISTS dbr_meta.releases (
    release_id    BIGSERIAL PRIMARY KEY,
    version_tag   TEXT NOT NULL UNIQUE,
    status        dbr_meta.release_status NOT NULL DEFAULT 'DRAFT',
    release_notes TEXT,
    created_by    TEXT NOT NULL DEFAULT current_user,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    frozen_at     TIMESTAMPTZ,
    deployed_at   TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS dbr_meta.release_tasks (
    release_id      BIGINT NOT NULL REFERENCES dbr_meta.releases(release_id) ON DELETE CASCADE,
    task_id         BIGINT NOT NULL REFERENCES dbr_meta.tasks(task_id) ON DELETE RESTRICT,
    execution_order INT NOT NULL,
    added_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (release_id, task_id),
    CONSTRAINT uq_release_exec_order UNIQUE (release_id, execution_order)
);

-- 5. Триггеры защиты машины состояний
CREATE OR REPLACE FUNCTION dbr_meta.trg_protect_task_scripts()
RETURNS TRIGGER AS $$
DECLARE
    v_task_status dbr_meta.task_status;
    v_rel_status  dbr_meta.release_status;
    v_target_task_id BIGINT;
BEGIN
    v_target_task_id := COALESCE(NEW.task_id, OLD.task_id);
    SELECT status INTO v_task_status FROM dbr_meta.tasks WHERE task_id = v_target_task_id;

    SELECT r.status INTO v_rel_status
    FROM dbr_meta.release_tasks rt
    JOIN dbr_meta.releases r ON r.release_id = rt.release_id
    WHERE rt.task_id = v_target_task_id AND r.status IN ('FROZEN', 'DEPLOYED')
    LIMIT 1;

    IF v_rel_status IS NOT NULL THEN
        RAISE EXCEPTION 'Операция запрещена: задача привязана к релизу в статусе %', v_rel_status;
    END IF;

    IF v_task_status = 'REGISTERED' AND TG_OP IN ('UPDATE', 'DELETE') THEN
        RAISE EXCEPTION 'Нельзя изменять зарегистрированный скрипт. Добавьте патч (--patch) или отмените задачу (revert).';
    END IF;

    IF v_task_status = 'REVERTED' THEN
        RAISE EXCEPTION 'Задача уже отменена (REVERTED) и закрыта для изменений.';
    END IF;

    RETURN COALESCE(NEW, OLD);
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS protect_task_scripts_trigger ON dbr_meta.task_scripts;
CREATE TRIGGER protect_task_scripts_trigger
    BEFORE INSERT OR UPDATE OR DELETE ON dbr_meta.task_scripts
    FOR EACH ROW EXECUTE FUNCTION dbr_meta.trg_protect_task_scripts();

CREATE OR REPLACE FUNCTION dbr_meta.trg_protect_release_composition()
RETURNS TRIGGER AS $$
DECLARE
    v_rel_status dbr_meta.release_status;
    v_task_status dbr_meta.task_status;
    v_target_rel_id BIGINT;
BEGIN
    v_target_rel_id := COALESCE(NEW.release_id, OLD.release_id);
    SELECT status INTO v_rel_status FROM dbr_meta.releases WHERE release_id = v_target_rel_id;

    IF v_rel_status <> 'DRAFT' THEN
        RAISE EXCEPTION 'Изменение состава релиза запрещено: текущий статус релиза — % (разрешено только в DRAFT)', v_rel_status;
    END IF;

    IF TG_OP = 'INSERT' THEN
        SELECT status INTO v_task_status FROM dbr_meta.tasks WHERE task_id = NEW.task_id;
        IF v_task_status <> 'REGISTERED' THEN
            RAISE EXCEPTION 'В релиз можно добавить только задачу в статусе REGISTERED (текущий: %)', v_task_status;
        END IF;

        IF EXISTS (
            SELECT 1 FROM dbr_meta.release_tasks rt
            JOIN dbr_meta.releases r ON r.release_id = rt.release_id
            WHERE rt.task_id = NEW.task_id AND r.status <> 'CANCELLED'
        ) THEN
            RAISE EXCEPTION 'Задача ID % уже включена в другой активный релиз', NEW.task_id;
        END IF;
    END IF;

    RETURN COALESCE(NEW, OLD);
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS protect_release_composition_trigger ON dbr_meta.release_tasks;
CREATE TRIGGER protect_release_composition_trigger
    BEFORE INSERT OR UPDATE OR DELETE ON dbr_meta.release_tasks
    FOR EACH ROW EXECUTE FUNCTION dbr_meta.trg_protect_release_composition();

CREATE OR REPLACE FUNCTION dbr_meta.trg_validate_release_transition()
RETURNS TRIGGER AS $$
BEGIN
    IF OLD.status = 'DEPLOYED' THEN
        RAISE EXCEPTION 'Релиз % уже установлен (DEPLOYED). Изменения запрещены.', OLD.version_tag;
    END IF;
    IF OLD.status = 'CANCELLED' THEN
        RAISE EXCEPTION 'Релиз % отменен (CANCELLED).', OLD.version_tag;
    END IF;

    IF NEW.status = 'FROZEN' AND OLD.status = 'DRAFT' THEN
        NEW.frozen_at := now();
    ELSIF NEW.status = 'DEPLOYED' AND OLD.status IN ('DRAFT', 'FROZEN') THEN
        NEW.deployed_at := now();
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS validate_release_transition_trigger ON dbr_meta.releases;
CREATE TRIGGER validate_release_transition_trigger
    BEFORE UPDATE OF status ON dbr_meta.releases
    FOR EACH ROW EXECUTE FUNCTION dbr_meta.trg_validate_release_transition();

-- 6. Представления для сборки релизов
CREATE OR REPLACE VIEW dbr_meta.v_unreleased_tasks AS
SELECT 
    t.task_id, t.jira_key, t.jira_url, t.description, t.author, t.registered_at,
    count(ts.script_id) AS scripts_count
FROM dbr_meta.tasks t
JOIN dbr_meta.task_scripts ts ON ts.task_id = t.task_id
WHERE t.status = 'REGISTERED'
  AND NOT EXISTS (
      SELECT 1 FROM dbr_meta.release_tasks rt
      JOIN dbr_meta.releases r ON r.release_id = rt.release_id
      WHERE rt.task_id = t.task_id AND r.status <> 'CANCELLED'
  )
GROUP BY t.task_id;

CREATE OR REPLACE VIEW dbr_meta.v_release_build_plan AS
SELECT 
    r.version_tag, r.status AS release_status, rt.execution_order,
    t.jira_key, ts.seq_num AS patch_seq, ts.file_name, ts.sql_content, ts.checksum
FROM dbr_meta.releases r
JOIN dbr_meta.release_tasks rt ON rt.release_id = r.release_id
JOIN dbr_meta.tasks t ON t.task_id = rt.task_id
JOIN dbr_meta.task_scripts ts ON ts.task_id = t.task_id
ORDER BY r.release_id, rt.execution_order, ts.seq_num;
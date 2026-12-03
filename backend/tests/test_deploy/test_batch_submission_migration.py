from alembic import command
from sqlalchemy import create_engine, inspect, text

from core.migrations import assert_schema_ready, prepare_database
from tests.test_delivery_migrations import config_for


def test_batch_submission_upgrade_preserves_old_batches_and_requires_backup(tmp_path, monkeypatch):
    import pytest
    path = tmp_path / "before.db"
    command.upgrade(config_for(path, monkeypatch), "0015_browser_sessions")
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    with engine.begin() as db:
        db.execute(text("INSERT INTO user (id,username,hashed_password,role,is_active,token_version) VALUES (1,'kept','hash','user',1,0)"))
        db.execute(text("INSERT INTO deploy_batch (id,name,source,operator_id,created_at) VALUES (1,'historical','manual',1,'2026-01-01')"))
    with pytest.raises(RuntimeError, match="backup-dir"):
        prepare_database(str(engine.url))
    assert "deploy_batch_submission" not in inspect(engine).get_table_names()
    backup = prepare_database(str(engine.url), str(tmp_path / "backups"))
    assert backup.is_file()
    with engine.connect() as db:
        assert_schema_ready(db)
        assert db.execute(text("SELECT name FROM deploy_batch WHERE id=1")).scalar_one() == "historical"
        assert db.execute(text("SELECT COUNT(*) FROM deploy_batch_submission")).scalar_one() == 0
        assert inspect(db).get_pk_constraint("deploy_batch_submission")["constrained_columns"] == ["operator_id", "idempotency_key"]
    assert prepare_database(str(engine.url)) is None
    engine.dispose()

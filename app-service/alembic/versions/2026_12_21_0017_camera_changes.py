"""Invalidate live camera checks at commit, without publishing any payloads."""

from alembic import op

revision = "0017_camera_changes"
down_revision = "0016_camera_context"
branch_labels = None
depends_on = None

SOURCES = {
    "tb_device_connections": "app_connect, is_blocked, device_id",
    "tb_device_gauges": "gauges, updated_at, type, device_id, is_deleted",
    "tb_devices": "sn, device_id, is_deleted",
    "tb_camera_authorities": "issuer_context, sn",
}


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("""
        CREATE FUNCTION camera_admission_changed() RETURNS trigger
        LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE previous_id integer; current_id integer;
        BEGIN
            IF TG_TABLE_NAME = 'tb_camera_authorities' THEN
                IF TG_OP <> 'INSERT' THEN
                    SELECT device_id INTO previous_id FROM tb_devices WHERE sn = OLD.sn;
                END IF;
                IF TG_OP <> 'DELETE' THEN
                    SELECT device_id INTO current_id FROM tb_devices WHERE sn = NEW.sn;
                END IF;
            ELSE
                IF TG_TABLE_NAME = 'tb_device_gauges' THEN
                    IF OLD.type IS DISTINCT FROM '84' AND NEW.type IS DISTINCT FROM '84' THEN RETURN NULL; END IF;
                    IF TG_OP = 'UPDATE' AND (OLD.device_id,OLD.type,OLD.is_deleted,OLD.updated_at,OLD.gauges)
                        IS NOT DISTINCT FROM (NEW.device_id,NEW.type,NEW.is_deleted,NEW.updated_at,NEW.gauges) THEN RETURN NULL; END IF;
                ELSIF TG_TABLE_NAME = 'tb_device_connections' THEN
                    IF TG_OP = 'UPDATE' AND (OLD.device_id,OLD.app_connect,OLD.is_blocked)
                        IS NOT DISTINCT FROM (NEW.device_id,NEW.app_connect,NEW.is_blocked) THEN RETURN NULL; END IF;
                END IF;
                previous_id := OLD.device_id;
                current_id := NEW.device_id;
            END IF;
            IF previous_id IS NOT NULL AND previous_id IS DISTINCT FROM current_id THEN
                PERFORM pg_notify('camera_admission_changed', previous_id::text);
            END IF;
            IF current_id IS NOT NULL THEN
                PERFORM pg_notify('camera_admission_changed', current_id::text);
            END IF;
            RETURN NULL;
        END $$""")
    for table, columns in SOURCES.items():
        op.execute(f"""CREATE TRIGGER camera_admission_changed
            AFTER INSERT OR DELETE OR UPDATE OF {columns} ON {table}
            FOR EACH ROW EXECUTE FUNCTION camera_admission_changed()""")


def downgrade() -> None:
    for table in SOURCES:
        op.execute(f"DROP TRIGGER camera_admission_changed ON {table}")
    op.execute("DROP FUNCTION camera_admission_changed()")

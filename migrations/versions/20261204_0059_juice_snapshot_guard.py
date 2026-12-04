"""Protect the reserved Juice Head financial snapshot in its existing table."""
from alembic import op
import sqlalchemy as sa

revision = '20261204_0059'
down_revision = '20261120_0058'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
CREATE FUNCTION protect_juice_head_snapshot() RETURNS trigger LANGUAGE plpgsql AS $guard$
DECLARE
    permit jsonb;
    old_reserved boolean := false;
    new_reserved boolean := false;
    entry record;
    before_item jsonb;
    after_item jsonb;
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        IF EXISTS (SELECT 1 FROM purchasing_owner_decisions
                   WHERE kind='COST' AND subject_key='JUICE_HEAD_SNAPSHOT:V2') THEN
            RAISE EXCEPTION 'Protected Juice Head financial snapshot cannot be truncated';
        END IF;
        RETURN NULL;
    END IF;
    IF TG_OP <> 'INSERT' THEN
        old_reserved := OLD.kind='COST' AND OLD.subject_key='JUICE_HEAD_SNAPSHOT:V2';
    END IF;
    IF TG_OP <> 'DELETE' THEN
        new_reserved := NEW.kind='COST' AND NEW.subject_key='JUICE_HEAD_SNAPSHOT:V2';
    END IF;
    IF NOT old_reserved AND NOT new_reserved THEN
        IF TG_OP='DELETE' THEN RETURN OLD; ELSE RETURN NEW; END IF;
    END IF;
    IF TG_OP='DELETE' OR (old_reserved AND NOT new_reserved) THEN
        RAISE EXCEPTION 'Protected Juice Head financial snapshot cannot be deleted or renamed';
    END IF;
    permit := NULLIF(current_setting('erupted.juice_snapshot_writer', true), '')::jsonb;
    IF permit IS NULL OR COALESCE(permit->>'action','') NOT IN ('PREPARED','APPROVED','SWITCHED','ACCEPTED','COST_ADJUSTMENT')
       OR (permit->>'actor_id')::bigint IS DISTINCT FROM NEW.actor_id
       OR (permit->>'version')::integer IS DISTINCT FROM NEW.version
       OR (NEW.value->>'version')::integer IS DISTINCT FROM NEW.version THEN
        RAISE EXCEPTION 'Protected Juice Head financial snapshot requires its authorized accounting writer';
    END IF;
    IF TG_OP='INSERT' THEN
        IF NEW.version<>1 OR NEW.value->>'state'<>'PENDING' OR permit->>'action'<>'PREPARED' THEN
            RAISE EXCEPTION 'Protected Juice Head snapshot must begin with preparation';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.version<>OLD.version+1 THEN
        RAISE EXCEPTION 'Protected Juice Head snapshot version must advance once';
    END IF;
    IF OLD.value->>'state'<>'PENDING' THEN
        FOR entry IN SELECT * FROM jsonb_each(OLD.value::jsonb) WHERE key IN (
            'id','snapshot_at','big_vendor_id','streamline_vendor_id','locations',
            'last_pre_switch_batch_id','approved_by','approved_at','baseline_token','historical')
        LOOP
            IF NEW.value::jsonb->entry.key IS DISTINCT FROM entry.value THEN
                RAISE EXCEPTION 'Approved Juice Head opening snapshot and historical evidence are immutable';
            END IF;
        END LOOP;
        IF (SELECT array_agg(key ORDER BY key) FROM jsonb_each(OLD.value::jsonb->'items'))
           IS DISTINCT FROM
           (SELECT array_agg(key ORDER BY key) FROM jsonb_each(NEW.value::jsonb->'items')) THEN
            RAISE EXCEPTION 'Approved Juice Head variation identities are immutable';
        END IF;
        FOR entry IN SELECT * FROM jsonb_each(OLD.value::jsonb->'items') LOOP
            before_item := entry.value;
            after_item := NEW.value::jsonb->'items'->entry.key;
            IF (before_item - 'remaining_quantity') IS DISTINCT FROM (after_item - 'remaining_quantity') THEN
                RAISE EXCEPTION 'Approved Juice Head quantities and original Big COGS are immutable';
            END IF;
            IF (after_item->>'remaining_quantity')::numeric < 0
               OR (after_item->>'remaining_quantity')::numeric > (before_item->>'remaining_quantity')::numeric
               OR (after_item->>'remaining_quantity') IS NULL THEN
                RAISE EXCEPTION 'Big snapshot remaining quantity cannot grow or become negative';
            END IF;
            IF permit->>'action'<>'ACCEPTED' AND after_item->>'remaining_quantity' IS DISTINCT FROM before_item->>'remaining_quantity' THEN
                RAISE EXCEPTION 'Only accepted allocation may consume Big quantity';
            END IF;
        END LOOP;
        IF (NEW.value->>'last_cutoff')::timestamptz < (OLD.value->>'last_cutoff')::timestamptz THEN
            RAISE EXCEPTION 'Accepted snapshot cutoff cannot move backward';
        END IF;
    END IF;
    RETURN NEW;
END $guard$;
CREATE TRIGGER juice_head_snapshot_guard BEFORE INSERT OR UPDATE OR DELETE
ON purchasing_owner_decisions FOR EACH ROW EXECUTE FUNCTION protect_juice_head_snapshot();
CREATE TRIGGER juice_head_snapshot_truncate_guard BEFORE TRUNCATE
ON purchasing_owner_decisions FOR EACH STATEMENT EXECUTE FUNCTION protect_juice_head_snapshot();
""")


def downgrade():
    if op.get_bind().scalar(sa.text(
            "SELECT EXISTS(SELECT 1 FROM purchasing_owner_decisions WHERE kind='COST' "
            "AND subject_key='JUICE_HEAD_SNAPSHOT:V2' AND value->>'state'<>'PENDING')")):
        raise RuntimeError('Approved Juice Head financial state requires its protection; downgrade refused')
    op.execute('DROP TRIGGER juice_head_snapshot_truncate_guard ON purchasing_owner_decisions')
    op.execute('DROP TRIGGER juice_head_snapshot_guard ON purchasing_owner_decisions')
    op.execute('DROP FUNCTION protect_juice_head_snapshot()')

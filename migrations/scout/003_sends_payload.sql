-- SKILLS-133086 security alerts (spec §6.7): an advisory is re-sent only if its severity rose
-- or a fix appeared since the last send. raw_items.metrics is overwritten on every collection,
-- so the state as sent is kept here: {"severity": ..., "packages": [...]} from
-- radar.scout.security.send_payload. Null for topic sends.
alter table sends add column payload jsonb;

-- 0003: installations gain a UNIQUE (platform, workspace_id).
-- The table's only key was the PK on installation_id, but lazy self-install
-- (Repository.upsert_installation) needs to ON CONFLICT-upsert at most one row
-- per workspace. This adds the second uniqueness that upsert targets; the PK on
-- installation_id is unchanged, and existing rows (one per (platform,
-- workspace_id)) satisfy it.
ALTER TABLE installations
    ADD CONSTRAINT installations_platform_workspace_unique
    UNIQUE (platform, workspace_id);

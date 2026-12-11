create schema if not exists users;
set search_path to users, public;

-- The progression_curator role (backend/server/auth_deps.py KNOWN_ROLES)
-- holds one capability, curate_progression: approve or reject guild kill
-- submissions, add and remove progression-board specials, and record or
-- remove kills by hand (the /api/admin/progression/* routes,
-- backend/server/api/raid_progression.py). Admins pass without the row.
--
-- The row sits after a seeds marker so the test schema leaser re-inserts it
-- after its TRUNCATE, as it does 0001's role_permissions seeds.

-- seeds
INSERT INTO role_permissions (role, capability) VALUES ('progression_curator', 'curate_progression')
ON CONFLICT DO NOTHING;

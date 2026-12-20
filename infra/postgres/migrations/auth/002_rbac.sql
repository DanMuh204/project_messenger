ALTER TABLE users
 ADD COLUMN IF NOT EXISTS role text NOT NULL DEFAULT 'user' CHECK(role IN ('user','admin')),
 ADD COLUMN IF NOT EXISTS is_active boolean NOT NULL DEFAULT true,
 ADD COLUMN IF NOT EXISTS must_change_password boolean NOT NULL DEFAULT false,
 ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now();
CREATE TABLE IF NOT EXISTS admin_audit_log (
 id bigserial PRIMARY KEY, created_at timestamptz NOT NULL DEFAULT now(),
 actor uuid NOT NULL REFERENCES users, target uuid NOT NULL REFERENCES users, action text NOT NULL
);

CREATE TABLE IF NOT EXISTS waf_settings (
 singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
 rate_limit integer NOT NULL CHECK(rate_limit BETWEEN 1 AND 10000)
);
INSERT INTO waf_settings(rate_limit) VALUES (100) ON CONFLICT DO NOTHING;

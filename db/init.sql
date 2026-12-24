-- Seed stateful PostgreSQL table for realistic buffer pool & working-set memory
CREATE TABLE IF NOT EXISTS items (
    id SERIAL PRIMARY KEY,
    category INT NOT NULL,
    score INT NOT NULL,
    payload TEXT NOT NULL
);

INSERT INTO items (category, score, payload)
SELECT
    (g % 100),
    (g * 17) % 10000,
    repeat(md5(g::text), 8)
FROM generate_series(1, 50000) AS g
ON CONFLICT DO NOTHING;

CREATE INDEX IF NOT EXISTS idx_items_cat_score ON items (category, score DESC);
ANALYZE items;

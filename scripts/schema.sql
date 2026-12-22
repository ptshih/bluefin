PRAGMA user_version = 1;

CREATE TABLE layers (
  name TEXT PRIMARY KEY,                -- public, rentcast, zillow
  rows INTEGER NOT NULL,                -- homes or facts written for this layer
  meta TEXT NOT NULL CHECK (json_valid(meta))
) STRICT;

CREATE TABLE homes (                    -- the public layer: one row per residential address
  seq  INTEGER PRIMARY KEY,             -- original order
  id   TEXT NOT NULL UNIQUE,
  data TEXT NOT NULL CHECK (json_valid(data)),
  CHECK (id = data ->> '$.id')
) STRICT;

CREATE TABLE facts (                    -- paid layers: one row per home per layer
  layer   TEXT NOT NULL,
  seq     INTEGER NOT NULL,             -- original order within the layer
  home_id TEXT NOT NULL,
  data    TEXT NOT NULL CHECK (json_valid(data)),
  PRIMARY KEY (layer, seq),
  UNIQUE (layer, home_id)
) STRICT;

-- Views are for inspection only. The server never reads them.
CREATE VIEW home_fields AS
  SELECT id, data ->> '$.address' AS address, data ->> '$.unit' AS unit, data ->> '$.zip' AS zip,
         data ->> '$.neighborhood' AS neighborhood, data ->> '$.lotSqft' AS lot_sqft,
         data ->> '$.yearBuilt' AS year_built
  FROM homes;

CREATE VIEW permits AS
  SELECT h.id AS home_id, p.value ->> '$.date' AS date, p.value ->> '$.year' AS year,
         p.value ->> '$.source' AS source, p.value ->> '$.tags' AS tags,
         p.value ->> '$.text' AS text, p.value ->> '$.value' AS value
  FROM homes h, json_each(h.data, '$.permits') p;

CREATE VIEW fact_values AS
  SELECT f.layer, f.home_id, e.key AS field, e.value
  FROM facts f, json_each(f.data) e;

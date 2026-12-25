-- 040_rankings_meta.sql
-- El ranking «Meta» de ufc.com, en su PROPIA tabla [R1] (15-dic-2026).
--
-- POR QUÉ EXISTE. ufc.com/rankings tiene desde diciembre dos pestañas:
--   · «Media» (bloque «All Rankings»): el de siempre, votado por periodistas,
--     13 divisiones con las dos P4P. Es el que va a `rankings`.
--   · «Meta» (bloque «All Meta Rankings»): un modelo matemático de ufc.com, sale
--     por defecto en la página, 11 divisiones y NINGUNA P4P.
-- El scraper viejo creía que los 24 bloques eran «escritorio + móvil» y se
-- quedaba, por división, con el que tuviera MÁS filas: el día que el Meta
-- tuviera una más, entraba en `rankings` sin que nadie lo viera. De ahí el
-- rumor de Diego Lopes nº1 del ligero (verdad en el Meta, falso en el Media).
--
-- TABLA APARTE A PROPÓSITO. Diez sitios leen `rankings` (campeón, ficha,
-- cartelera, el modelo de predicción...). El Meta no debe entrar en ninguno:
-- solo lo lee la pestaña «Meta» de /clasificacion (R2).
--
-- LA ESCRIBE SOLO src/scrapers/rankings.py (refresh-rankings.yml): borra el
-- snapshot del día y lo reescribe, y NO escribe uno nuevo si el contenido es el
-- mismo que el último guardado (posiciones, campeones, cambios y el texto
-- «Last updated» de ufc.com).
--
-- rank_position 0 = campeón (is_champion), igual que en `rankings`.
-- rank_change 999 = «NR» (entra nuevo), igual que en `rankings`.
-- ufc_updated_text = el pie de la pestaña, tal cual («Last updated: Saturday,
--   Dec. 12»). Sin año: es texto para enseñar, no una fecha.
--
-- 🪤 scripts/fusionar_fichas.py (rama t1/fusion) ABORTA si hay una clave ajena
-- a fighters que no esté en su HANDLED_COLUMNS: esta tabla le añade
-- rankings_meta.fighter_id. Antes de fusionar con la 040 aplicada hay que
-- añadirla allí, con la clave de duplicado (division, snapshot_date), igual que
-- `rankings`. ON DELETE SET NULL: si se borra una ficha, el puesto se queda con
-- su nombre y el siguiente scrape lo vuelve a casar.
--
-- Aditiva e idempotente (IF NOT EXISTS), en una transacción y con lock_timeout.
-- La web vieja no la lee: aplicarla no cambia nada visible. Se aplica ANTES de
-- desplegar el código que la escribe (si falta, el scraper guarda el Media,
-- avisa y sale en rojo). Aplicación MANUAL con el rol dueño. NUNCA en viernes
-- ni en sábado.

BEGIN;

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS rankings_meta (
    id               SERIAL PRIMARY KEY,
    division         TEXT NOT NULL,
    rank_position    INTEGER NOT NULL CHECK (rank_position >= 0),
    fighter_id       INTEGER REFERENCES fighters(id) ON DELETE SET NULL,
    fighter_name     TEXT NOT NULL,
    is_champion      BOOLEAN NOT NULL DEFAULT FALSE,
    rank_change      INTEGER,
    snapshot_date    DATE NOT NULL,
    ufc_updated_text TEXT,
    CONSTRAINT rankings_meta_slot_key UNIQUE (division, rank_position, snapshot_date)
);

-- The web reads the latest snapshot (max(snapshot_date)) and the scraper
-- compares against it: both go by date first.
CREATE INDEX IF NOT EXISTS idx_rankings_meta_snapshot_division
    ON rankings_meta (snapshot_date, division);

COMMENT ON TABLE rankings_meta IS
    'Ranking «Meta» de ufc.com (bloque «All Meta Rankings»), aparte del de periodistas (`rankings`). Lo escribe src/scrapers/rankings.py; lo lee solo la pestaña Meta de /clasificacion.';

-- La web la lee con `mma_app_readonly` (R2).
GRANT SELECT ON TABLE rankings_meta TO mma_app_readonly;

-- 🪤 A PROPÓSITO: NO se le da SELECT a `mma_prediction_ro`. El modelo lee
-- `rankings`, y el Meta no entra en él.

COMMIT;

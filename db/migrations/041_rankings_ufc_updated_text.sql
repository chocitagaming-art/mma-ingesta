-- 041_rankings_ufc_updated_text.sql
-- La fecha que da ufc.com al ranking de periodistas [dat-5 / s35] (19-dic-2026).
--
-- POR QUÉ EXISTE. /clasificacion decía «actualizados el 10 dic» para el ranking
-- de periodistas (pestaña «Media» de ufc.com): era el día en que lo RECOGIMOS
-- (rankings.snapshot_date), y ufc.com lo había actualizado el 8 («Last updated:
-- Tuesday, Dec. 08»). El Meta ya guarda su pie (rankings_meta.ufc_updated_text,
-- migración 040) y la web enseña esa fecha; esto hace lo mismo con `rankings`.
--
-- ufc_updated_text = el pie de la pestaña «Media», tal cual («Last updated:
--   Tuesday, Dec. 08»). Sin año: es texto para enseñar, y la web saca el día con
--   lib/ufc-updated-date.ts (el año, el de snapshot_date). NULL = no se recogió
--   (todas las filas anteriores a esta migración, y el Wayback del backfill).
--
-- LA ESCRIBE src/scrapers/rankings.py (refresh-rankings.yml) en cada fila del
-- snapshot, y forma parte de lo que compara «sin cambios». La primera pasada
-- tras aplicarla reescribe UNA vez el snapshot (mismas posiciones, ahora con el
-- texto); las siguientes, no. Las filas viejas se quedan en NULL: la web enseña
-- su snapshot_date, como antes, hasta esa pasada (domingo 10:00Z o martes 22:00Z).
--
-- ORDEN. La web (rankings.ts) lee la columna con to_jsonb(r) ->> 'ufc_updated_text':
-- sin la columna da NULL, así que la web se puede desplegar antes o después. El
-- scraper pregunta a pg_attribute si existe: sin ella guarda el ranking sin el
-- texto y sale en ROJO para que alguien aplique esta migración. Lo limpio:
-- primero esta migración, luego la ingesta, luego la web.
--
-- PERMISOS. mma_app_readonly ya lee `rankings` con un GRANT de TABLA (las
-- columnas nuevas le llegan solas); el GRANT de abajo, que no cambia nada si ya
-- lo tiene, deja escrito que la web la lee. mma_prediction_ro también lee
-- `rankings` por tabla: el modelo no la usa y no se toca.
--
-- Aditiva e idempotente (IF NOT EXISTS), en una transacción y con lock_timeout.
-- Una columna anulable sin valor por omisión: no reescribe la tabla. Aplicación
-- MANUAL con el rol dueño. NUNCA en viernes ni en sábado.

BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE rankings ADD COLUMN IF NOT EXISTS ufc_updated_text TEXT;

COMMENT ON COLUMN rankings.ufc_updated_text IS
    'Pie de la pestaña Media de ufc.com/rankings, literal (Last updated: Tuesday, Dec. 08). Lo escribe src/scrapers/rankings.py; la web saca de él la fecha de /clasificacion.';

GRANT SELECT ON TABLE rankings TO mma_app_readonly;

COMMIT;

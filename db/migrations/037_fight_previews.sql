-- 037_fight_previews.sql
-- Previsión PROVISIONAL del modelo para los combates PRÓXIMOS (prox-1,
-- 8-dic-2026): por combate, la probabilidad que da el modelo HOY, recalculada
-- cada mañana.
--
-- POR QUÉ EXISTE. La ficha de un combate próximo tiene que enseñar lo que dice
-- el modelo sin que nadie pulse nada ni llame a Render. Hasta ahora eso solo
-- existía el viernes, al congelar (fight_forecasts, la 035), o pidiéndolo a
-- mano al servicio. Con esta tabla la web lo lee como cualquier otro dato.
--
-- 🪤 NO ES LA CONGELADA. La congelada (fight_forecasts, source='model') es lo
-- que se dijo ANTES de la velada y es la que se mide; esta cambia cada día con
-- los datos nuevos. Si un combate tiene las dos, MANDA LA CONGELADA: quien lea
-- usa fight_previews solo cuando no hay fila en fight_forecasts.
--
-- LO ESCRIBE SOLO scripts/calcular_previas.py (cada mañana, detrás de
-- refresh-upcoming: .github/workflows/refresh-previews.yml, con --aplicar).
-- Hace UPSERT por fight_id de los combates próximos (no cancelados, sin
-- resultado, de un evento que aún no ha empezado y dentro de la ventana) y
-- BORRA las filas de los que ya no lo son. Un evento empezado no se recalcula
-- (la cartelera del sábado sí, esa mañana, si aún no ha empezado).
--
-- LAS DOS ESQUINAS SE GUARDAN, igual que en la 035: quien lea compara
-- (red_fighter_id, blue_fighter_id) con las esquinas de hoy de fights; si
-- salen al revés usa 1 - p_red y, si es OTRA pareja, descarta la fila.
--
-- detail (jsonb), con la misma forma que fight_forecasts source='model':
--   topFeatures, methodPrediction, lowConfidence, modelTrainedAt, context
--
-- ON DELETE CASCADE A PROPÓSITO, al revés que la 035. Esto es provisional y se
-- rehace cada mañana: si una limpieza borra un combate o un luchador, su
-- previsión se va con él.
-- 🪤 PERO scripts/fusionar_fichas.py (rama t1/fusion) lee de pg_constraint
-- TODAS las claves ajenas a fighters y ABORTA si alguna no está en su
-- HANDLED_COLUMNS: esta tabla le añade dos (fight_previews.red_fighter_id y
-- fight_previews.blue_fighter_id), igual que la 035 le añadió las suyas.
-- Antes de fusionar con la 037 aplicada, la fusión tiene que tratarlas: lo
-- natural es BORRAR las previas del duplicado y del que se conserva (la
-- mañana siguiente se recalculan con la ficha buena), no repuntarlas.
--
-- Aditiva e idempotente (IF NOT EXISTS), en una transacción y con lock_timeout,
-- como la 035. La web vieja no la lee: aplicarla no cambia nada visible.
-- Aplicación MANUAL con el rol dueño. NUNCA en viernes ni en sábado.

BEGIN;

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS fight_previews (
    fight_id         INTEGER PRIMARY KEY REFERENCES fights(id) ON DELETE CASCADE,
    -- Las esquinas con las que se calculó (ver la cabecera).
    red_fighter_id   INTEGER NOT NULL REFERENCES fighters(id) ON DELETE CASCADE,
    blue_fighter_id  INTEGER NOT NULL REFERENCES fighters(id) ON DELETE CASCADE,
    -- Probabilidad de que gane el ROJO de red_fighter_id.
    p_red            NUMERIC NOT NULL CHECK (p_red >= 0 AND p_red <= 1),
    detail           JSONB NOT NULL DEFAULT '{}'::jsonb,
    -- Cuándo se calculó (cada mañana se pisa).
    computed_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (red_fighter_id <> blue_fighter_id)
);

COMMENT ON TABLE fight_previews IS
    'Previsión provisional del modelo para los combates próximos, recalculada cada mañana por scripts/calcular_previas.py. No es la congelada: si hay fila en fight_forecasts, manda esa.';
COMMENT ON COLUMN fight_previews.p_red IS
    'Probabilidad de victoria del rojo de red_fighter_id. Si fights trae la pareja al revés, usar 1 - p_red; si es otra pareja, descartar.';

-- La web la lee con `mma_app_readonly`. Sin este GRANT la consulta reventaría
-- con "permission denied" y el bloque no saldría nunca.
GRANT SELECT ON TABLE fight_previews TO mma_app_readonly;

-- 🪤 A PROPÓSITO: NO se le da SELECT a `mma_prediction_ro`. El servicio de
-- predicción calcula, no lee lo calculado (la misma nota en la 026 y la 035).

COMMIT;

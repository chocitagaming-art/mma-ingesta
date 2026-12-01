-- 035_fight_forecasts.sql
-- Pronósticos CONGELADOS antes de cada velada (p-1, 1-dic-2026): por combate,
-- las tres cifras que se publican el viernes —la nuestra («Pronóstico MMA
-- Status»), la del modelo y la de las casas— guardadas ANTES de que empiece.
--
-- POR QUÉ EXISTE. Hasta hoy lo único que quedaba eran ficheros sueltos en
-- docs/ARCHIVO/veladas (medicion_*.json, la página publicada, card.json y
-- odds.json). De la 1100 no se guardó nada y ya no se puede rehacer: un
-- pronóstico calculado DESPUÉS no es un pronóstico. Con la tabla, la web puede
-- enseñar «Pronósticos de la velada» (p-2), medir el historial (p-4/p-5) y
-- «modelo contra casas» en el directo (t6-4) sin llamar a Render el sábado.
--
-- LO ESCRIBE SOLO scripts/congelar_pronosticos.py (con --aplicar y el rol
-- dueño). Es INMUTABLE por diseño: el script inserta con ON CONFLICT DO NOTHING
-- y solo sobrescribe con --reemplazar. Ningún cron la toca.
--
-- LAS DOS ESQUINAS SE GUARDAN A PROPÓSITO. Los fight_id de una velada próxima
-- se han barajado alguna vez (i5; en la 1095, 18697→18696 y compañía). Quien
-- lea compara (red_fighter_id, blue_fighter_id) con las esquinas de hoy de
-- fights: si salen al revés, usa 1 - p_red; si es OTRA pareja, descarta la fila.
--
-- detail (jsonb), según la fuente:
--   model : topFeatures, methodPrediction, lowConfidence, modelTrainedAt, context
--   casas : cuotas brutas {red, blue}, fuente, momento y margen
--   ours  : methods (KO/sumisión/decisión por esquina) y, en el archivo, pick
--
-- Aditiva e idempotente (IF NOT EXISTS), en una transacción y con lock_timeout,
-- como la 031 y la 034. La web vieja no la lee: aplicarla no cambia nada visible.
-- Aplicación MANUAL con el rol dueño. NUNCA en viernes ni en sábado.
--
-- 🪤 Las claves ajenas NO llevan ON DELETE CASCADE, a diferencia del resto de
-- tablas hijas de fights: un pronóstico congelado no debe desaparecer en
-- silencio. Si un script de limpieza o de fusión de fichas borra un combate o
-- un luchador con pronóstico, fallará con la violación de la clave: hay que
-- repuntar antes fight_forecasts (como se hace con fights y fight_stats).
-- A 1-dic-2026 NINGUNO lo hace todavía, y hay que añadirlo antes de la primera
-- fusión o limpieza posterior a cargar el archivo (u-i6f, en la tanda de
-- fusiones): un UPDATE de red_fighter_id/blue_fighter_id del duplicado al que
-- se conserva (con su prueba) en scripts/fusionar_fichas.py y en
-- src/scrapers/merge_duplicate_fighters.py, consolidate_fighters.py y
-- reconcile.py; y en src/scrapers/cleanup_orphan_fights.py y
-- scripts/clean_duplicate_fights.py, si borran un combate con pronóstico, mover
-- antes sus filas al combate que se queda. Si se repunta fights SIN repuntar
-- esta tabla, la fila pasa a ser «otra pareja» y quien la lee la descarta.

BEGIN;

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS fight_forecasts (
    fight_id         INTEGER NOT NULL REFERENCES fights(id),
    -- 'ours' = Pronóstico MMA Status · 'model' = el modelo · 'casas' = las casas sin margen
    source           TEXT NOT NULL CHECK (source IN ('ours', 'model', 'casas')),
    -- Las esquinas tal y como estaban al congelar (ver la cabecera).
    red_fighter_id   INTEGER NOT NULL REFERENCES fighters(id),
    blue_fighter_id  INTEGER NOT NULL REFERENCES fighters(id),
    -- Probabilidad de que gane el ROJO. 0,5 es «a la par»: nunca cuenta como acierto.
    p_red            NUMERIC NOT NULL CHECK (p_red >= 0 AND p_red <= 1),
    -- La frase del porqué (la nuestra); NULL en el modelo, las casas y el archivo.
    reason           TEXT,
    detail           JSONB NOT NULL DEFAULT '{}'::jsonb,
    -- Cuándo se congeló. En el archivo, la hora de la captura de cuotas de ese día.
    frozen_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- 'viernes' (el flujo de cada semana) o 'archivo:prediccion-1099'…
    origin           TEXT NOT NULL CHECK (origin <> ''),
    PRIMARY KEY (fight_id, source),
    CHECK (red_fighter_id <> blue_fighter_id)
);

COMMENT ON TABLE fight_forecasts IS
    'Pronósticos congelados antes de cada velada: nuestro, el modelo y las casas sin margen. Inmutable; la escribe solo scripts/congelar_pronosticos.py.';
COMMENT ON COLUMN fight_forecasts.p_red IS
    'Probabilidad de victoria del rojo de red_fighter_id. Si fights trae la pareja al revés, usar 1 - p_red; si es otra pareja, descartar.';

-- La web (p-2) la lee con `mma_app_readonly`. Sin este GRANT la consulta
-- reventaría con "permission denied" (la página tiene try/catch, pero el bloque
-- no saldría nunca y nadie sabría por qué).
GRANT SELECT ON TABLE fight_forecasts TO mma_app_readonly;

-- 🪤 A PROPÓSITO: NO se le da SELECT a `mma_prediction_ro`. El servicio de
-- predicción no lee lo congelado (ver la misma nota en la 026).

COMMIT;

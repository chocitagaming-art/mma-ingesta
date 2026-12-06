-- 036_fights_bout_label.sql
-- El rótulo de cada pelea tal como lo escribe UFCStats [b-rotulo-titulo, 7-dic-2026]:
-- «Light Heavyweight Bout», «UFC Heavyweight Title Bout», «Ultimate Fighter 33
-- Welterweight Tournament Title Bout», «Road to UFC Season 4 Flyweight Tournament
-- Title Bout». Para saber qué es cinturón SIN adivinarlo por los 5 asaltos (el
-- 6-dic hubo que corregir 4 combates a mano por esa deducción).
--
-- LO ESCRIBE backfill_results (paso final de refresh_upcoming), con la misma
-- ficha de UFCStats que ya abre para el resultado: cero peticiones de más. Antes
-- de escribir pregunta a information_schema si la columna existe; mientras no
-- exista, cuenta `bout_label_sin_columna` y sigue (no rompe la transacción).
-- NULL = UFCStats aún no la ha publicado (veladas futuras) o no se ha rellenado.
--
-- Aditiva e idempotente (IF NOT EXISTS), en una transacción y con lock_timeout,
-- como la 031, la 034 y la 035. La web vieja no la lee: aplicarla no cambia nada
-- visible. Aplicación MANUAL con el rol dueño. NUNCA en viernes ni en sábado.

BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE fights
    ADD COLUMN IF NOT EXISTS bout_label TEXT;

COMMENT ON COLUMN fights.bout_label IS
    'Rótulo de UFCStats de la pelea, literal («UFC Heavyweight Title Bout», «... Tournament Title Bout»). Lo escribe backfill_results.';

COMMIT;

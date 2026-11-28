-- 034_hall_of_fame_fight_id.sql
-- Salón de la Fama (28-nov-2026): cada pelea del Ala de Combate enlaza a SU
-- combate exacto (/fights/<id>). Por el par de luchadores no basta: 7 de las 11
-- tienen revancha (Griffin-Bonnar, Hughes-Trigg, Rua-Henderson, Jones-Gustafsson,
-- Lawler-MacDonald, Silva-Sonnen, Zhang-Jędrzejczyk: más de un combate).
-- El id lo escribe src/scrapers/seed_hall_of_fame.py (FIGHT_ID), que antes
-- comprueba que ese combate es de esas dos esquinas; si no, lo deja en NULL.
-- NULL = la tarjeta no enlaza a ningún combate (la web vieja ni la lee).
--
-- Aditiva e idempotente, en una transacción y con lock_timeout, como la 031.
-- La lectura de la web ya tiene SELECT sobre hall_of_fame (la columna nueva entra).
-- Aplicación MANUAL o vía seed-hall-of-fame.yml, que la aplica antes del seed.

BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE hall_of_fame
    ADD COLUMN IF NOT EXISTS fight_id INTEGER REFERENCES fights(id) ON DELETE SET NULL;

COMMENT ON COLUMN hall_of_fame.fight_id IS
    'Ala de Combate: el combate exacto (fights.id). Lo escribe seed_hall_of_fame.py tras comprobar las esquinas.';

COMMIT;

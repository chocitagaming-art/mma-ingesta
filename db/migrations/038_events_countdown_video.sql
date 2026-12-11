-- El COUNTDOWN de la velada, en vídeo: el programa oficial de la UFC que
-- presenta los combates estelares. Y, con él, su título real, que es lo que
-- impide que la página mienta.
--
-- Hermana de la 022 (faceoff_video_id), de la 027 (el directo), de la 029 (el
-- título del careo y la pareja del pesaje) y de la 033 (la rueda de prensa), y
-- con la misma forma: guardamos el video id de 11 chars y el front deriva el
-- reproductor. NULL = no hay Countdown, y entonces NO SE PINTA NADA. Un hueco
-- vacío es preferible a enseñar un vídeo que no es el de esta velada.
--
-- El rótulo lo pone el vídeo, no el JSX: por eso viaja el título. Es el
-- razonamiento de la 027 y de la 029, que lo pagó: el 16-sep-2026 una frase
-- fija anunció como CAREO OFICIAL un short de 17 segundos.
--
-- ES OTRO ACTO, y por eso es OTRA COLUMNA. Es lo PRIMERO que se publica en la
-- semana de la velada. Medido el 11-dic-2026 sobre las ~4.000 últimas subidas
-- del canal oficial (UCvgfXK4nTYKudb0rFR6noLA, de ene a dic-2026): los 9
-- «UFC <N> Countdown - Full Episode» de las numeradas 325-335 salieron TODOS
-- el domingo de antes, 6 días antes de la velada, y duran de 23 a 49 minutos.
-- El orden de la semana es countdown, careo, rueda de prensa y pesaje.
--
-- LA RELLENAN DOS ESCRITORES, como el pesaje:
--   · el cron src/scrapers/match_countdown.py (refresh-countdown.yml, solo las
--     numeradas), que es FIRST-WRITER-WINS: solo escribe mientras la columna
--     está a NULL;
--   · a mano, scripts/fijar_videos_evento.py --countdown (título pedido al
--     oembed, aviso de short, simulación por defecto), que SÍ sobrescribe: es la
--     vía para corregir lo que el cron meta mal.
--
-- Ejemplo real verificado el 11-dic-2026 con el oembed y la API (evento 1097,
-- UFC 335, velada del 12-dic):
--   pNMSq3ligSo · «UFC 335 Countdown - Full Episode» · canal UFC (oficial)
--               · publicado el 6-dic-2026 · 39:39
--
-- Lectura de la web: events ya es legible por mma_app_readonly con un GRANT de
-- TABLA (comprobado para la 033 el 22-oct), así que las columnas nuevas le
-- llegan sin GRANT.
--
-- Sin CHECK de formato del id, como la 022, la 029 y la 033: la forma (11
-- caracteres [A-Za-z0-9_-]) la vigilan los dos escritores, y el cron solo
-- escribe ids que ha leído del propio canal.
--
-- Aditiva e idempotente: dos columnas que admiten NULL y sin DEFAULT, que en
-- PostgreSQL es solo catálogo (no reescribe la tabla), y se puede aplicar dos
-- veces. La copia diaria (mma-docs, backup-db.yml) no necesita nada: su puerta
-- de cordura compara FILAS por tabla, y esto no cambia ninguna.

-- La ficha y la portada leen events en cada visita: si alguien la tiene cogida,
-- mejor fallar en rojo a los 10 s que dejar la web esperando detrás del ALTER.
SET lock_timeout = '10s';

ALTER TABLE events ADD COLUMN IF NOT EXISTS countdown_video_id TEXT;
ALTER TABLE events ADD COLUMN IF NOT EXISTS countdown_video_title TEXT;

COMMENT ON COLUMN events.countdown_video_id IS
  'Video id (11 chars) del COUNTDOWN oficial de la UFC (el Full Episode), lo primero que se publica en la semana: 6 dias antes de la velada. NULL = no hay Countdown y el reproductor NO SE PINTA. Lo rellena el cron match_countdown (first-writer-wins: solo con la columna a NULL) o a mano scripts/fijar_videos_evento.py --countdown, que si sobrescribe.';

COMMENT ON COLUMN events.countdown_video_title IS
  'Titulo REAL del video del Countdown, tal cual lo publica YouTube. Mismo motivo que faceoff_video_title, weighin_video_title y press_video_title: el rotulo lo pone el video y no una frase nuestra. NULL = no se pinta rotulo propio.';

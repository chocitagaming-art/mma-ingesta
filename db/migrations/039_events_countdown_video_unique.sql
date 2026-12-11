-- UN COUNTDOWN, UNA VELADA: índice ÚNICO parcial sobre events.countdown_video_id.
--
-- Revisión de Codex del 11-dic-2026 sobre la 038. El cron (match_countdown)
-- escribe con `countdown_video_id IS NULL AND NOT EXISTS (... el mismo id en
-- otra fila)`, pero el NOT EXISTS no lo garantiza: dos transacciones que
-- actualizan veladas DISTINTAS pueden pasar la guarda antes de que ninguna
-- confirme, y las dos escriben. Y el manual (scripts/fijar_videos_evento.py
-- --countdown), que sobrescribe a propósito, podía poner en una velada un id
-- que ya tenía otra. Un mismo vídeo en dos veladas es, como mínimo, una de las
-- dos mintiendo. Lo garantiza la base, no el código.
--
-- Los dos escritores ya cuentan con esto: ante el UniqueViolation hacen
-- rollback y lo dicen (el cron salta esa velada y sigue con las demás; el
-- manual aborta explicando que el vídeo ya está en otra velada).
--
-- PARCIAL (WHERE ... IS NOT NULL): los NULL no cuentan, que son casi todas las
-- filas. Mismo patrón que idx_events_source de la 004.
--
-- SIN CONCURRENTLY, a propósito. events es pequeña (792 filas medidas el
-- 26-ago-2026 en la cabecera de la 028; hoy ~800): el índice se construye en
-- milisegundos con un bloqueo SHARE, que NO frena las lecturas de la web, solo
-- las escrituras de esos milisegundos. CONCURRENTLY tardaría más, no cabe en
-- una transacción y, si falla a medias, deja un índice INVALID que hay que
-- borrar a mano.
--
-- Si ya hubiera un id repetido (hoy no puede: la 038 está recién estrenada y el
-- cron tiene la guarda NOT EXISTS), la creación falla en rojo diciendo qué valor
-- está duplicado y no se aplica nada: se arregla esa fila a mano y se repite.
-- Comprobación previa, por si acaso (debe devolver 0 filas):
--   SELECT countdown_video_id, array_agg(id) FROM events
--   WHERE countdown_video_id IS NOT NULL
--   GROUP BY 1 HAVING count(*) > 1;
--
-- Idempotente (IF NOT EXISTS): se puede aplicar dos veces. Requiere la 038.

-- La ficha y la portada leen events en cada visita: si alguien la tiene cogida,
-- mejor fallar en rojo a los 10 s que dejar a nadie esperando detrás.
SET lock_timeout = '10s';

CREATE UNIQUE INDEX IF NOT EXISTS events_countdown_video_id_key
  ON events (countdown_video_id)
  WHERE countdown_video_id IS NOT NULL;

// Despertador: a Cloudflare Worker with a Cron Trigger that wakes up the GitHub
// Actions workflows of this repo that must run on time, via workflow_dispatch.
//
// WHY: GitHub's scheduler serves our crons when it wants. refresh-upcoming.yml
// (cron 06:00Z) has arrived 7 to 13 h late every day since November, and some
// days not at all (1-dic; 9-dic-2026, still missing at 19:30Z). The face-off
// and weigh-in crons of a fight week suffer the same. A workflow_dispatch, on
// the other hand, starts within seconds (verified 26-jul, run 30203474005).
//
// WHAT IT FIRES (and nothing else, see PERMITIDOS):
//   - refresh-upcoming.yml  once a day, in the 06:00Z slot. refresh-previews.yml
//                           follows it by workflow_run, so it needs no dispatch.
//   - refresh-faceoffs.yml  every 20 min from Friday 16:00Z to Saturday 04:00Z.
//   - refresh-weighins.yml  every hour in that same window.
//   Since 14-dic-2026 (sola-1), at the hours of their own GitHub crons:
//   - live-results.yml      every 20 min from Saturday 00:00Z to Sunday 08:40Z.
//   - consolidate-results.yml  Saturday 08:00Z; Sunday 08:00, 11:00, 15:00Z.
//   - refresh-officials.yml Sunday 09:00Z. Dispatched it looks back 30 days, not
//                           the 60 of its cron, which still runs, late.
//   - refresh-bonuses.yml   Monday 08:00Z.
//   - refresh-odds.yml      every day 12:00Z.
//   Since 15-dic-2026 (D1), on top of its own Wednesday 14:00Z cron:
//   - refresh-rankings.yml  Sunday 10:00Z (the morning after the card) and
//                           Tuesday 22:00Z. ufc.com updates its rankings
//                           between cards, not on a fixed day. A pass only
//                           replaces that day's snapshot, and the scraper's
//                           guard keeps the last good one if the page comes
//                           back cropped.
//                           DEPLOY ONLY AFTER R1 IS IN MAIN: before R1 the
//                           scraper merges ufc.com's Meta and Media tabs and
//                           keeps whichever has more rows, so every extra pass
//                           could load the Meta ranking into `rankings`.
//   Since 14-dic-2026 (sola-2), every hour of every day:
//   - live-sentinel.yml     at :00. It reads the DB and decides by itself: no
//                           card within 5 h, it ends green in seconds.
//   - live-watchdog.yml     at :40, never in the sentinel's slot. A card that has
//                           just started has no live samples yet: the watchdog
//                           itself allows for that, whatever the minute.
// They all accept a dispatch without inputs, and have `concurrency` with
// cancel-in-progress: false, so a late GitHub cron on top of a dispatch is one
// more idempotent pass. ACCEPTED (Codex, 9-dic): they keep GitHub's default of
// ONE pending run per group, so a manual refresh-upcoming with `forzar_evento`
// that is still PENDING behind a running pass can be replaced by a later
// automatic one. That run shows as "cancelled" in
// `gh run list -w refresh-upcoming.yml`: if so, launch the manual one again
// once the group is idle. Never launch a forced one around 06:00Z.
//
// THE SENTINEL WAS VETOED UNTIL 14-DIC-2026. It counts the live runs and then
// dispatches the loop, in two separate steps. With GitHub's default queue of one,
// a relay queued in between was CANCELLED (the 11-jul-2026 trap), and waking the
// sentinel 24 times a day multiplied that window (Codex, 9-dic-2026). Since that
// day the loop and the capture have `queue: max`: an extra dispatch waits in line
// and the race costs, at worst, a spare loop. DO NOT deploy the sentinel here
// against a main without that `queue: max`.
// While one sentinel sleeps, the hourly ones replace each other in its queue and
// show as "cancelled". Normal: notify-on-failure.yml does not report those.
//
// The Worker does NOT compute when a card starts and NEVER dispatches
// live-event-loop.yml or capture-live-samples.yml: that is the sentinel's job.
//
// SECRET: GITHUB_DISPATCH_TOKEN, a fine-grained token limited to the
// mma-ingesta repo with "Actions: read and write" and nothing else, stored with
// `wrangler secret put GITHUB_DISPATCH_TOKEN`. Never in this file or in
// wrangler.toml (this repo is public). Logs never carry GitHub's error body or
// an exception message: only the workflow, the HTTP status and a fixed category.
//
// Deploy and verification steps are at the top of wrangler.toml.

export const REPO = "chocitagaming-art/mma-ingesta";
export const REF = "main";
// The only identity this project uses with third parties. Never an email.
export const USER_AGENT = "MMAStatusBot/1.0 (+https://mmastatus.app)";

const CARTELERA = "refresh-upcoming.yml";
const CAREOS = "refresh-faceoffs.yml";
const PESAJES = "refresh-weighins.yml";
const RESULTADOS = "live-results.yml";
const CONSOLIDAR = "consolidate-results.yml";
const ARBITROS = "refresh-officials.yml";
const BONUS = "refresh-bonuses.yml";
const CUOTAS = "refresh-odds.yml";
const RANKINGS = "refresh-rankings.yml";
const CENTINELA = "live-sentinel.yml";
const VIGILANTE = "live-watchdog.yml";

// Whitelist: dispararWorkflow refuses anything that is not here.
export const PERMITIDOS = Object.freeze([
  CENTINELA, VIGILANTE,
  CARTELERA, CAREOS, PESAJES, RESULTADOS, CONSOLIDAR, ARBITROS, BONUS, CUOTAS,
  RANKINGS,
]);

const DOMINGO = 0;
const LUNES = 1;
const MARTES = 2;
const VIERNES = 5;
const SABADO = 6;
const INICIO_VENTANA_VIERNES = 16; // Friday 16:00Z, inclusive
const FIN_VENTANA_SABADO = 4; // Saturday 04:00Z, exclusive
const FIN_RESULTADOS_DOMINGO = 9; // Sunday 09:00Z, exclusive
const HORA_CARTELERA = 6; // the 06:00Z slot, like refresh-upcoming's own cron
const HORA_CUOTAS = 12;

// Weekly tasks, once each in the first slot of the hour: [workflow, day, hour UTC].
const SEMANALES = [
  [CONSOLIDAR, SABADO, 8], // Friday-night cards
  [CONSOLIDAR, DOMINGO, 8],
  [CONSOLIDAR, DOMINGO, 11],
  [CONSOLIDAR, DOMINGO, 15],
  [ARBITROS, DOMINGO, 9],
  [BONUS, LUNES, 8],
  [RANKINGS, DOMINGO, 10], // the morning after the card
  [RANKINGS, MARTES, 22], // Tuesday night; Wednesday 14:00Z is its own cron
];

const TIMEOUT_MS = 15_000;

/** True inside the fight-week window: Friday 16:00Z to Saturday 04:00Z. */
function enVentanaDeVelada(fecha) {
  const dia = fecha.getUTCDay();
  const hora = fecha.getUTCHours();
  return (
    (dia === VIERNES && hora >= INICIO_VENTANA_VIERNES) ||
    (dia === SABADO && hora < FIN_VENTANA_SABADO)
  );
}

/** True in live-results' window: Saturday 00:00Z to Sunday 08:59Z. */
function enVentanaDeResultados(fecha) {
  const dia = fecha.getUTCDay();
  return dia === SABADO || (dia === DOMINGO && fecha.getUTCHours() < FIN_RESULTADOS_DOMINGO);
}

/**
 * Pure: which workflows to dispatch at this instant. The cron fires every
 * 20 min, so "the first slot of the hour" is minute 0-19 (it tolerates a
 * trigger that arrives a few seconds late).
 * @param {Date} fecha
 * @returns {string[]}
 */
export function planDeDisparos(fecha) {
  const primeraDeLaHora = fecha.getUTCMinutes() < 20;
  const dia = fecha.getUTCDay();
  const hora = fecha.getUTCHours();
  const plan = [];
  if (primeraDeLaHora) plan.push(CENTINELA);
  if (fecha.getUTCMinutes() >= 40) plan.push(VIGILANTE);
  if (primeraDeLaHora && hora === HORA_CARTELERA) plan.push(CARTELERA);
  if (enVentanaDeVelada(fecha)) {
    plan.push(CAREOS);
    if (primeraDeLaHora) plan.push(PESAJES);
  }
  if (enVentanaDeResultados(fecha)) plan.push(RESULTADOS);
  if (primeraDeLaHora) {
    for (const [workflow, d, h] of SEMANALES) {
      if (d === dia && h === hora) plan.push(workflow);
    }
    if (hora === HORA_CUOTAS) plan.push(CUOTAS);
  }
  return plan;
}

/**
 * POST one workflow_dispatch. Never throws: returns {workflow, ok, status?, error?}.
 * GitHub answers 204 No Content when it accepts the dispatch. `error` is always
 * a fixed category (plus the status): never a response body or an exception
 * message, which could carry a credential into the logs.
 */
export async function dispararWorkflow(workflow, token, fetchFn) {
  if (!PERMITIDOS.includes(workflow)) {
    return { workflow, ok: false, error: "fuera de la lista blanca" };
  }
  const url = `https://api.github.com/repos/${REPO}/actions/workflows/${workflow}/dispatches`;
  try {
    const respuesta = await fetchFn(url, {
      method: "POST",
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${token}`,
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
      },
      body: JSON.stringify({ ref: REF }),
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
    if (respuesta.status === 204) return { workflow, ok: true, status: 204 };
    return { workflow, ok: false, status: respuesta.status, error: `rechazado por GitHub (HTTP ${respuesta.status})` };
  } catch (e) {
    const tiempo = e && (e.name === "TimeoutError" || e.name === "AbortError");
    return { workflow, ok: false, error: tiempo ? "sin respuesta a tiempo" : "fallo de red" };
  }
}

/**
 * Dispatch everything the plan asks for at `fecha`, one after another. A
 * failure is logged and does not stop the rest. Never throws.
 */
export async function despertar(fecha, env, fetchFn, log = console) {
  const plan = planDeDisparos(fecha);
  if (plan.length === 0) return [];

  // A secret pasted through PowerShell (Get-Clipboard | wrangler secret put)
  // arrived with a UTF-8 BOM in front, and GitHub answered 401 to every
  // dispatch (x-i11, 11-dic). Strip it and any stray whitespace or newline.
  const token = env && typeof env.GITHUB_DISPATCH_TOKEN === "string"
    ? env.GITHUB_DISPATCH_TOKEN.replace(/^﻿+/, "").trim()
    : "";
  if (!token) {
    log.error(`despertador: falta el secreto GITHUB_DISPATCH_TOKEN; no se lanza ${plan.join(", ")}`);
    return plan.map((workflow) => ({ workflow, ok: false, error: "sin token" }));
  }

  const resultados = [];
  for (const workflow of plan) {
    const r = await dispararWorkflow(workflow, token, fetchFn);
    resultados.push(r);
    if (r.ok) log.log(`despertador: ${workflow} lanzado (${fecha.toISOString()})`);
    else log.error(`despertador: FALLO al lanzar ${workflow}: ${r.error}`);
  }
  return resultados;
}

/**
 * Wake up and, if any dispatch failed, reject AFTER trying them all, so
 * Cloudflare marks the cron run as failed instead of green. The message only
 * names workflows and fixed categories.
 */
export async function despertarOFallar(fecha, env, fetchFn, log = console) {
  const resultados = await despertar(fecha, env, fetchFn, log);
  const fallos = resultados.filter((r) => !r.ok);
  if (fallos.length > 0) {
    throw new Error(`despertador: ${fallos.length} de ${resultados.length} sin lanzar: ` +
      fallos.map((r) => `${r.workflow} (${r.error})`).join(", "));
  }
  return resultados;
}

export default {
  async scheduled(controller, env, ctx) {
    // Workers can throw "Illegal invocation" on a detached `fetch`: wrap it.
    const fetchFn = (url, init) => fetch(url, init);
    ctx.waitUntil(despertarOFallar(new Date(controller.scheduledTime), env, fetchFn));
  },
};

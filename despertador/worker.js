// Despertador: a Cloudflare Worker with a Cron Trigger that wakes up three
// GitHub Actions workflows of this repo on time, via workflow_dispatch.
//
// WHY: GitHub's scheduler serves the hourly cron of live-sentinel.yml when it
// wants. Measured with `gh run list` from 22-nov to 1-dic-2026: 1 to 4 runs a
// day out of 24 requested, with gaps of 6 to 14 h. The sentinel only looks 5 h
// ahead (it cannot look further: SUENO_MAXIMO_MINUTOS = 300), so on a fight
// night it is likely that no sentinel lands in its window. A workflow_dispatch,
// on the other hand, starts within seconds (verified 26-jul, run 30203474005).
//
// WHAT IT FIRES (and nothing else, see PERMITIDOS):
//   - live-sentinel.yml     once an hour, every day.
//   - refresh-upcoming.yml  once a day, in the 06:00Z slot (its own GitHub cron
//                           has arrived 7 to 13 h late since November and some
//                           days not at all: 9-dic-2026). refresh-previews.yml
//                           follows it by workflow_run, so it needs no dispatch.
//   - refresh-faceoffs.yml  every 20 min from Friday 16:00Z to Saturday 04:00Z.
//   - refresh-weighins.yml  every hour in that same window.
// All four accept a dispatch without inputs and then behave like their cron.
// All four have `concurrency` with cancel-in-progress: false (a late GitHub
// cron on top of the dispatch is one more idempotent pass), and the sentinel
// checks for a live loop or capture AFTER sleeping, so an extra wake-up never
// launches the live loop twice. The Worker NEVER dispatches live-event-loop.yml
// or capture-live-samples.yml: only the sentinel decides that.
//
// SECRET: GITHUB_DISPATCH_TOKEN, a fine-grained token limited to the
// mma-ingesta repo with "Actions: read and write" and nothing else, stored with
// `wrangler secret put GITHUB_DISPATCH_TOKEN`. Never in this file or in
// wrangler.toml (this repo is public).
//
// Deploy and verification steps are at the top of wrangler.toml.

export const REPO = "chocitagaming-art/mma-ingesta";
export const REF = "main";
// The only identity this project uses with third parties. Never an email.
export const USER_AGENT = "MMAStatusBot/1.0 (+https://mmastatus.app)";

const CENTINELA = "live-sentinel.yml";
const CARTELERA = "refresh-upcoming.yml";
const CAREOS = "refresh-faceoffs.yml";
const PESAJES = "refresh-weighins.yml";

// Whitelist: dispararWorkflow refuses anything that is not here.
export const PERMITIDOS = Object.freeze([CENTINELA, CARTELERA, CAREOS, PESAJES]);

const VIERNES = 5;
const SABADO = 6;
const INICIO_VENTANA_VIERNES = 16; // Friday 16:00Z, inclusive
const FIN_VENTANA_SABADO = 4; // Saturday 04:00Z, exclusive
const HORA_CARTELERA = 6; // the 06:00Z slot, like refresh-upcoming's own cron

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

/**
 * Pure: which workflows to dispatch at this instant. The cron fires every
 * 20 min, so "the first slot of the hour" is minute 0-19 (it tolerates a
 * trigger that arrives a few seconds late).
 * @param {Date} fecha
 * @returns {string[]}
 */
export function planDeDisparos(fecha) {
  const primeraDeLaHora = fecha.getUTCMinutes() < 20;
  const plan = [];
  if (primeraDeLaHora) plan.push(CENTINELA);
  if (primeraDeLaHora && fecha.getUTCHours() === HORA_CARTELERA) plan.push(CARTELERA);
  if (enVentanaDeVelada(fecha)) {
    plan.push(CAREOS);
    if (primeraDeLaHora) plan.push(PESAJES);
  }
  return plan;
}

/**
 * POST one workflow_dispatch. Never throws: returns {workflow, ok, status?, error?}.
 * GitHub answers 204 No Content when it accepts the dispatch.
 */
export async function dispararWorkflow(workflow, token, fetchFn) {
  if (!PERMITIDOS.includes(workflow)) {
    return { workflow, ok: false, error: `${workflow} no esta en la lista blanca` };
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
    // GitHub's error body is a short JSON message; it never echoes the token.
    const detalle = (await respuesta.text().catch(() => "")).slice(0, 300);
    return { workflow, ok: false, status: respuesta.status, error: `HTTP ${respuesta.status} ${detalle}`.trim() };
  } catch (e) {
    return { workflow, ok: false, error: String(e && e.message ? e.message : e) };
  }
}

/**
 * Dispatch everything the plan asks for at `fecha`, one after another. A
 * failure is logged and does not stop the rest. Never throws.
 */
export async function despertar(fecha, env, fetchFn, log = console) {
  const plan = planDeDisparos(fecha);
  if (plan.length === 0) return [];

  const token = env && env.GITHUB_DISPATCH_TOKEN;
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

export default {
  async scheduled(controller, env, ctx) {
    // Workers can throw "Illegal invocation" on a detached `fetch`: wrap it.
    const fetchFn = (url, init) => fetch(url, init);
    ctx.waitUntil(despertar(new Date(controller.scheduledTime), env, fetchFn));
  },
};

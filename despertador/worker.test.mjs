// Tests for the wake-up Worker. Run with: node --test despertador/
// No network: every test that dispatches uses a fake fetch.
import { test } from "node:test";
import assert from "node:assert/strict";

import worker, {
  PERMITIDOS,
  REPO,
  USER_AGENT,
  despertar,
  dispararWorkflow,
  planDeDisparos,
} from "./worker.js";

const CENTINELA = "live-sentinel.yml";
const CARTELERA = "refresh-upcoming.yml";
const CAREOS = "refresh-faceoffs.yml";
const PESAJES = "refresh-weighins.yml";

// 1-dic-2026 is a Tuesday; the fight week is Friday 4 and Saturday 5.
const utc = (iso) => new Date(`${iso}Z`);

function fetchFalso(respuestas = {}) {
  const llamadas = [];
  const fn = async (url, init) => {
    llamadas.push({ url, init });
    const workflow = url.split("/workflows/")[1]?.split("/")[0];
    const estado = respuestas[workflow] ?? 204;
    if (estado === "red") throw new TypeError("network down");
    return new Response(estado === 204 ? null : "boom", { status: estado });
  };
  return { fn, llamadas };
}

function logFalso() {
  const lineas = { info: [], error: [] };
  return {
    lineas,
    log: (...a) => lineas.info.push(a.join(" ")),
    error: (...a) => lineas.error.push(a.join(" ")),
  };
}

const ENV = { GITHUB_DISPATCH_TOKEN: "secreto-de-prueba" };

// ---------------------------------------------------------------- the plan

test("plan_martes_10h_solo_centinela", () => {
  assert.deepEqual(planDeDisparos(utc("2026-12-01T10:05:00")), [CENTINELA]);
  assert.deepEqual(planDeDisparos(utc("2026-12-01T10:25:00")), []);
  assert.deepEqual(planDeDisparos(utc("2026-12-01T10:45:00")), []);
});

test("plan_viernes_ventana", () => {
  assert.deepEqual(planDeDisparos(utc("2026-12-04T15:40:00")), []);
  assert.deepEqual(planDeDisparos(utc("2026-12-04T16:00:00")), [CENTINELA, CAREOS, PESAJES]);
  assert.deepEqual(planDeDisparos(utc("2026-12-04T16:20:00")), [CAREOS]);
  assert.deepEqual(planDeDisparos(utc("2026-12-04T16:40:00")), [CAREOS]);
  assert.deepEqual(planDeDisparos(utc("2026-12-04T17:00:00")), [CENTINELA, CAREOS, PESAJES]);
  // The window crosses midnight into Saturday.
  assert.deepEqual(planDeDisparos(utc("2026-12-05T00:00:00")), [CENTINELA, CAREOS, PESAJES]);
  assert.deepEqual(planDeDisparos(utc("2026-12-05T03:40:00")), [CAREOS]);
});

test("plan_sabado_0400Z_cierra_la_ventana", () => {
  assert.deepEqual(planDeDisparos(utc("2026-12-05T04:00:00")), [CENTINELA]);
  assert.deepEqual(planDeDisparos(utc("2026-12-05T04:20:00")), []);
  // Saturday evening (the fights themselves): only the sentinel, hourly.
  assert.deepEqual(planDeDisparos(utc("2026-12-05T22:00:00")), [CENTINELA]);
});

test("plan_tolera_que_el_cron_llegue_unos_segundos_tarde", () => {
  assert.deepEqual(planDeDisparos(utc("2026-12-01T10:00:37")), [CENTINELA]);
  assert.deepEqual(planDeDisparos(utc("2026-12-01T10:19:59")), [CENTINELA]);
});

test("nunca_lanza_bucle_ni_captura", () => {
  // The 504 twenty-minute slots of a whole week, Monday 00:00Z onwards.
  const inicio = utc("2026-11-30T00:00:00").getTime();
  const vistos = new Set();
  for (let i = 0; i < 7 * 24 * 3; i++) {
    for (const wf of planDeDisparos(new Date(inicio + i * 20 * 60 * 1000))) {
      vistos.add(wf);
    }
  }
  assert.ok(!vistos.has("live-event-loop.yml"));
  assert.ok(!vistos.has("capture-live-samples.yml"));
  assert.deepEqual([...vistos].sort(), [...PERMITIDOS].sort());
  assert.ok(!PERMITIDOS.includes("live-event-loop.yml"));
  assert.ok(!PERMITIDOS.includes("capture-live-samples.yml"));
  assert.ok(Object.isFrozen(PERMITIDOS));
});

test("el_centinela_suena_cada_hora_de_la_semana", () => {
  const inicio = utc("2026-11-30T00:00:00").getTime();
  let veces = 0;
  for (let i = 0; i < 7 * 24 * 3; i++) {
    if (planDeDisparos(new Date(inicio + i * 20 * 60 * 1000)).includes(CENTINELA)) veces++;
  }
  assert.equal(veces, 7 * 24);
});

test("plan_cartelera_una_vez_al_dia_a_las_06Z", () => {
  // Wednesday 9-dic-2026: GitHub's own 06:00Z cron had not run by 19:30Z.
  assert.deepEqual(planDeDisparos(utc("2026-12-09T06:00:00")), [CENTINELA, CARTELERA]);
  assert.deepEqual(planDeDisparos(utc("2026-12-09T06:19:59")), [CENTINELA, CARTELERA]);
  assert.deepEqual(planDeDisparos(utc("2026-12-09T06:20:00")), []);
  assert.deepEqual(planDeDisparos(utc("2026-12-09T05:40:00")), []);
  assert.deepEqual(planDeDisparos(utc("2026-12-09T07:00:00")), [CENTINELA]);
  // Saturday 06:00Z is outside the fight-week window: sentinel and card only.
  assert.deepEqual(planDeDisparos(utc("2026-12-12T06:00:00")), [CENTINELA, CARTELERA]);
});

test("la_cartelera_suena_una_vez_cada_dia_de_la_semana", () => {
  const inicio = utc("2026-11-30T00:00:00").getTime();
  const dias = [];
  for (let i = 0; i < 7 * 24 * 3; i++) {
    const fecha = new Date(inicio + i * 20 * 60 * 1000);
    if (planDeDisparos(fecha).includes(CARTELERA)) dias.push(fecha.toISOString());
  }
  assert.equal(dias.length, 7);
  for (const d of dias) assert.match(d, /T06:00:00\.000Z$/);
});

test("dispatch_de_la_cartelera_va_sin_inputs", async () => {
  const { fn, llamadas } = fetchFalso();
  const resultado = await dispararWorkflow(CARTELERA, "secreto-de-prueba", fn);
  assert.equal(resultado.ok, true);
  assert.match(llamadas[0].url, /refresh-upcoming\.yml\/dispatches$/);
  // Never forzar_evento: that input is only for a human who saw a real drop.
  assert.deepEqual(JSON.parse(llamadas[0].init.body), { ref: "main" });
});

// ------------------------------------------------------------ the dispatch

test("dispatch_usa_la_identidad_y_el_repo", async () => {
  const { fn, llamadas } = fetchFalso();
  const resultado = await dispararWorkflow(CENTINELA, "secreto-de-prueba", fn);

  assert.equal(resultado.ok, true);
  assert.equal(llamadas.length, 1);
  const { url, init } = llamadas[0];
  assert.equal(REPO, "chocitagaming-art/mma-ingesta");
  assert.equal(
    url,
    "https://api.github.com/repos/chocitagaming-art/mma-ingesta/actions/workflows/live-sentinel.yml/dispatches",
  );
  assert.equal(init.method, "POST");
  assert.deepEqual(JSON.parse(init.body), { ref: "main" });
  assert.equal(USER_AGENT, "MMAStatusBot/1.0 (+https://mmastatus.app)");
  assert.equal(init.headers["User-Agent"], USER_AGENT);
  assert.equal(init.headers.Authorization, "Bearer secreto-de-prueba");
  for (const [nombre, valor] of Object.entries(init.headers)) {
    assert.ok(!String(valor).includes("@"), `no email in headers: ${nombre}`);
  }
});

test("lista_blanca_impide_disparar_otro_workflow", async () => {
  const { fn, llamadas } = fetchFalso();
  for (const wf of ["live-event-loop.yml", "capture-live-samples.yml", "../x.yml"]) {
    const resultado = await dispararWorkflow(wf, "secreto-de-prueba", fn);
    assert.equal(resultado.ok, false);
    assert.match(resultado.error, /lista blanca/);
  }
  assert.equal(llamadas.length, 0);
});

test("un_fallo_de_github_no_corta_los_demas", async () => {
  const { fn, llamadas } = fetchFalso({ [CAREOS]: 502 });
  const { log, error, lineas } = logFalso();

  const resultados = await despertar(utc("2026-12-04T16:00:00"), ENV, fn, { log, error });

  assert.deepEqual(
    llamadas.map((l) => l.url.split("/workflows/")[1].split("/")[0]),
    [CENTINELA, CAREOS, PESAJES],
  );
  assert.deepEqual(
    resultados.map((r) => [r.workflow, r.ok]),
    [[CENTINELA, true], [CAREOS, false], [PESAJES, true]],
  );
  assert.equal(lineas.error.length, 1);
  assert.match(lineas.error[0], /refresh-faceoffs\.yml.*502/);
});

test("un_corte_de_red_tampoco_lanza_excepcion", async () => {
  const { fn } = fetchFalso({ [CENTINELA]: "red" });
  const { log, error, lineas } = logFalso();

  const resultados = await despertar(utc("2026-12-04T16:00:00"), ENV, fn, { log, error });

  assert.equal(resultados.length, 3);
  assert.equal(resultados[0].ok, false);
  assert.equal(resultados[1].ok, true);
  assert.match(lineas.error[0], /network down/);
});

test("sin_token_no_llama_a_github_y_lo_dice", async () => {
  const { fn, llamadas } = fetchFalso();
  const { log, error, lineas } = logFalso();

  const resultados = await despertar(utc("2026-12-01T10:00:00"), {}, fn, { log, error });

  assert.equal(llamadas.length, 0);
  assert.deepEqual(resultados.map((r) => r.ok), [false]);
  assert.match(lineas.error[0], /GITHUB_DISPATCH_TOKEN/);
});

test("hueco_sin_nada_que_lanzar_no_llama_a_github", async () => {
  const { fn, llamadas } = fetchFalso();
  const resultados = await despertar(utc("2026-12-01T10:20:00"), ENV, fn, logFalso());
  assert.equal(llamadas.length, 0);
  assert.deepEqual(resultados, []);
});

test("el_token_nunca_sale_en_los_logs", async () => {
  const { fn } = fetchFalso({ [CAREOS]: 401 });
  const { log, error, lineas } = logFalso();
  await despertar(utc("2026-12-04T16:00:00"), ENV, fn, { log, error });
  for (const linea of [...lineas.info, ...lineas.error]) {
    assert.ok(!linea.includes("secreto-de-prueba"), linea);
  }
});

test("scheduled_usa_la_hora_del_cron_y_espera_al_trabajo", async () => {
  const llamadas = [];
  const original = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    llamadas.push(url);
    return new Response(null, { status: 204 });
  };
  try {
    const pendientes = [];
    const ctx = { waitUntil: (p) => pendientes.push(p) };
    const controller = { scheduledTime: utc("2026-12-01T10:00:00").getTime(), cron: "*/20 * * * *" };
    await worker.scheduled(controller, ENV, ctx);
    assert.equal(pendientes.length, 1);
    await Promise.all(pendientes);
  } finally {
    globalThis.fetch = original;
  }
  assert.equal(llamadas.length, 1);
  assert.match(llamadas[0], /live-sentinel\.yml\/dispatches$/);
});

// Tests for the wake-up Worker. Run with: node --test despertador/
// No network: every test that dispatches uses a fake fetch.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import worker, {
  CRON_PING,
  PERMITIDOS,
  PING_TIMEOUT_MS,
  REPO,
  USER_AGENT,
  despertar,
  despertarOFallar,
  dispararWorkflow,
  pingPrediccion,
  planDeDisparos,
} from "./worker.js";

const CENTINELA = "live-sentinel.yml";
const VIGILANTE = "live-watchdog.yml";
const CARTELERA = "refresh-upcoming.yml";
const CAREOS = "refresh-faceoffs.yml";
const PESAJES = "refresh-weighins.yml";
const RESULTADOS = "live-results.yml";
const CONSOLIDAR = "consolidate-results.yml";
const ARBITROS = "refresh-officials.yml";
const BONUS = "refresh-bonuses.yml";
const CUOTAS = "refresh-odds.yml";
const CONGELAR = "freeze-forecasts.yml";
const RANKINGS = "refresh-rankings.yml";

// 1-dic-2026 is a Tuesday; the fight week is Friday 4 and Saturday 5.
const utc = (iso) => new Date(`${iso}Z`);
const SECRETO = "secreto-de-prueba";

function fetchFalso(respuestas = {}) {
  const llamadas = [];
  const fn = async (url, init) => {
    llamadas.push({ url, init });
    const workflow = url.split("/workflows/")[1]?.split("/")[0];
    const estado = respuestas[workflow] ?? 204;
    if (estado === "red") throw new TypeError(`network down, token ${SECRETO}`);
    if (estado === "tiempo") {
      const e = new Error(`timed out with ${SECRETO}`);
      e.name = "TimeoutError";
      throw e;
    }
    // A hostile body that echoes the credential: it must never reach a log.
    return new Response(estado === 204 ? null : `{"message":"bad ${SECRETO}"}`, { status: estado });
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

const ENV = { GITHUB_DISPATCH_TOKEN: SECRETO };

function semana() {
  // The 504 twenty-minute slots of a whole week, Monday 30-nov 00:00Z onwards.
  const inicio = utc("2026-11-30T00:00:00").getTime();
  return Array.from({ length: 7 * 24 * 3 }, (_, i) => new Date(inicio + i * 20 * 60 * 1000));
}

// The plan without the two hourly ones, to read the rest of the clock alone.
const sinHorarios = (fecha) =>
  planDeDisparos(fecha).filter((wf) => wf !== CENTINELA && wf !== VIGILANTE);

// ---------------------------------------------------------------- the plan

test("centinela_cada_hora_en_punto", () => {
  const huecos = semana().filter((f) => planDeDisparos(f).includes(CENTINELA));
  assert.equal(huecos.length, 168);
  for (const f of huecos) assert.ok(f.getUTCMinutes() < 20, f.toISOString());
  // First in its slot: nothing in front of it can delay a fight night.
  for (const f of huecos) assert.equal(planDeDisparos(f)[0], CENTINELA);
  // A trigger a few seconds late still counts.
  assert.ok(planDeDisparos(utc("2026-12-01T17:00:37")).includes(CENTINELA));
});

test("vigilante_en_el_40", () => {
  const huecos = semana().filter((f) => planDeDisparos(f).includes(VIGILANTE));
  assert.equal(huecos.length, 168);
  for (const f of huecos) {
    assert.ok(f.getUTCMinutes() >= 40, f.toISOString());
    assert.ok(!planDeDisparos(f).includes(CENTINELA), f.toISOString());
  }
});

test("plan_martes_fuera_de_las_06Z_solo_centinela_y_vigilante", () => {
  assert.deepEqual(planDeDisparos(utc("2026-12-01T10:00:00")), [CENTINELA]);
  assert.deepEqual(planDeDisparos(utc("2026-12-01T10:20:00")), []);
  assert.deepEqual(planDeDisparos(utc("2026-12-01T10:40:00")), [VIGILANTE]);
  assert.deepEqual(sinHorarios(utc("2026-12-01T10:05:00")), []);
  assert.deepEqual(sinHorarios(utc("2026-12-01T10:25:00")), []);
  assert.deepEqual(sinHorarios(utc("2026-12-01T05:40:00")), []);
});

test("plan_cartelera_una_vez_al_dia_a_las_06Z", () => {
  // Wednesday 9-dic-2026: GitHub's own 06:00Z cron had not run by 19:30Z.
  assert.deepEqual(sinHorarios(utc("2026-12-09T06:00:00")), [CARTELERA]);
  assert.deepEqual(sinHorarios(utc("2026-12-09T06:00:37")), [CARTELERA]);
  assert.deepEqual(sinHorarios(utc("2026-12-09T06:19:59")), [CARTELERA]);
  assert.deepEqual(sinHorarios(utc("2026-12-09T06:20:00")), []);
  assert.deepEqual(sinHorarios(utc("2026-12-09T07:00:00")), []);
  // Saturday 06:00Z is outside the fight-week window: no face-offs.
  assert.deepEqual(sinHorarios(utc("2026-12-12T06:00:00")), [CARTELERA, RESULTADOS]);
});

test("plan_viernes_ventana", () => {
  assert.deepEqual(sinHorarios(utc("2026-12-04T15:40:00")), []);
  assert.deepEqual(sinHorarios(utc("2026-12-04T16:00:00")), [CAREOS, PESAJES]);
  assert.deepEqual(sinHorarios(utc("2026-12-04T16:20:00")), [CAREOS]);
  assert.deepEqual(sinHorarios(utc("2026-12-04T16:40:00")), [CAREOS]);
  assert.deepEqual(sinHorarios(utc("2026-12-04T17:00:00")), [CAREOS, PESAJES]);
  // The window crosses midnight into Saturday.
  assert.deepEqual(sinHorarios(utc("2026-12-05T00:00:00")), [CAREOS, PESAJES, RESULTADOS]);
  assert.deepEqual(sinHorarios(utc("2026-12-05T03:40:00")), [CAREOS, RESULTADOS]);
});

test("plan_sabado_0400Z_cierra_la_ventana", () => {
  assert.deepEqual(sinHorarios(utc("2026-12-05T04:00:00")), [RESULTADOS]);
  assert.deepEqual(sinHorarios(utc("2026-12-05T04:20:00")), [RESULTADOS]);
  // Saturday evening (the fights themselves): only the results backup.
  assert.deepEqual(sinHorarios(utc("2026-12-05T22:00:00")), [RESULTADOS]);
});

test("live_results_de_sabado_0000Z_a_domingo_0840Z", () => {
  assert.ok(!sinHorarios(utc("2026-12-04T23:40:00")).includes(RESULTADOS));
  assert.ok(sinHorarios(utc("2026-12-05T00:00:00")).includes(RESULTADOS));
  assert.ok(sinHorarios(utc("2026-12-06T08:40:00")).includes(RESULTADOS));
  assert.ok(!sinHorarios(utc("2026-12-06T09:00:00")).includes(RESULTADOS));
});

test("sabado_0800Z_consolida_las_veladas_de_viernes", () => {
  assert.deepEqual(sinHorarios(utc("2026-12-05T08:00:00")), [RESULTADOS, CONSOLIDAR]);
  assert.deepEqual(sinHorarios(utc("2026-12-05T11:00:00")), [RESULTADOS]);
});

test("domingo_0800Z", () => {
  assert.deepEqual(planDeDisparos(utc("2026-12-06T08:00:00")), [CENTINELA, RESULTADOS, CONSOLIDAR]);
  assert.deepEqual(planDeDisparos(utc("2026-12-06T08:20:00")), [RESULTADOS]);
});

test("domingo_0900Z_cierra_live_results", () => {
  assert.deepEqual(planDeDisparos(utc("2026-12-06T09:00:00")), [CENTINELA, ARBITROS]);
  assert.deepEqual(planDeDisparos(utc("2026-12-06T11:00:00")), [CENTINELA, CONSOLIDAR]);
  assert.deepEqual(planDeDisparos(utc("2026-12-06T15:00:00")), [CENTINELA, CONSOLIDAR]);
});

test("lunes_0800Z", () => {
  assert.deepEqual(planDeDisparos(utc("2026-12-07T08:00:00")), [CENTINELA, BONUS]);
});

test("martes_1200Z", () => {
  assert.deepEqual(planDeDisparos(utc("2026-12-01T12:00:00")), [CENTINELA, CUOTAS]);
  assert.deepEqual(planDeDisparos(utc("2026-12-01T12:20:00")), []);
});

test("rankings_domingo_1000Z_y_martes_2200Z", () => {
  // [D1] Sunday after the card and Tuesday night, on top of Wednesday's own cron.
  assert.deepEqual(planDeDisparos(utc("2026-12-06T10:00:00")), [CENTINELA, RANKINGS]);
  assert.deepEqual(planDeDisparos(utc("2026-12-06T10:00:37")), [CENTINELA, RANKINGS]);
  assert.deepEqual(planDeDisparos(utc("2026-12-01T22:00:00")), [CENTINELA, RANKINGS]);
  // Once per hour: the 20-min cron must not fire it three times.
  for (const iso of ["2026-12-06T10:20:00", "2026-12-06T10:40:00", "2026-12-01T22:20:00", "2026-12-01T22:40:00"]) {
    assert.ok(!planDeDisparos(utc(iso)).includes(RANKINGS), iso);
  }
  // The same hours on other days, and the neighbouring hours, do not.
  for (const iso of ["2026-12-01T10:00:00", "2026-12-06T22:00:00", "2026-12-06T09:00:00",
    "2026-12-06T11:00:00", "2026-12-01T21:00:00", "2026-12-01T23:00:00", "2026-12-02T14:00:00"]) {
    assert.ok(!planDeDisparos(utc(iso)).includes(RANKINGS), iso);
  }
  // In a whole week: exactly those two slots and no other.
  const huecos = semana().filter((f) => planDeDisparos(f).includes(RANKINGS)).map((f) => f.toISOString());
  assert.deepEqual(huecos, ["2026-12-01T22:00:00.000Z", "2026-12-06T10:00:00.000Z"]);
});

test("congelar_viernes_2000Z_y_sabado_1000Z_con_cuotas_una_hora_antes", () => {
  // [sola-7] Friday after the weigh-in, and Saturday for whatever is missing.
  const huecos = (wf) => semana().filter((f) => planDeDisparos(f).includes(wf)).map((f) => f.toISOString());
  assert.deepEqual(huecos(CONGELAR).sort(), ["2026-12-04T20:00:00.000Z", "2026-12-05T10:00:00.000Z"]);
  for (const iso of ["2026-12-04T19:00:00.000Z", "2026-12-05T09:00:00.000Z"]) {
    assert.ok(huecos(CUOTAS).includes(iso), iso);
  }
});

test("nunca_lanza_bucle_ni_captura", () => {
  const vistos = new Set();
  for (const fecha of semana()) for (const wf of planDeDisparos(fecha)) vistos.add(wf);
  for (const prohibido of ["live-event-loop.yml", "capture-live-samples.yml"]) {
    assert.ok(!vistos.has(prohibido), prohibido);
    assert.ok(!PERMITIDOS.includes(prohibido), prohibido);
  }
  assert.deepEqual([...vistos].sort(), [...PERMITIDOS].sort());
  assert.ok(Object.isFrozen(PERMITIDOS));
});

test("recuento_de_una_semana", () => {
  const cuenta = Object.fromEntries(PERMITIDOS.map((wf) => [wf, 0]));
  const horasCartelera = [];
  let maximo = 0;
  for (const fecha of semana()) {
    const plan = planDeDisparos(fecha);
    maximo = Math.max(maximo, plan.length);
    assert.equal(new Set(plan).size, plan.length, `repetido: ${fecha.toISOString()}`);
    for (const wf of plan) {
      cuenta[wf]++;
      if (wf === CARTELERA) horasCartelera.push(fecha.toISOString());
    }
  }
  // 7 cards; Friday 16Z-24Z + Saturday 0Z-4Z = 12 hours: 36 face-offs, 12 weigh-ins.
  // Results: 72 slots on Saturday + 27 on Sunday until 08:40Z.
  assert.deepEqual(cuenta, {
    [CARTELERA]: 7, [CAREOS]: 36, [PESAJES]: 12,
    [RESULTADOS]: 99, [CONSOLIDAR]: 4, [ARBITROS]: 1, [BONUS]: 1, [CUOTAS]: 9,
    [RANKINGS]: 2, [CONGELAR]: 2, [CENTINELA]: 168, [VIGILANTE]: 168,
  });
  assert.equal(Object.values(cuenta).reduce((a, b) => a + b), 509);
  assert.equal(maximo, 4);
  for (const h of horasCartelera) assert.match(h, /T06:00:00\.000Z$/);
});

// ------------------------------------------------------------ the dispatch

test("dispatch_usa_la_identidad_y_el_repo", async () => {
  const { fn, llamadas } = fetchFalso();
  const resultado = await dispararWorkflow(CARTELERA, SECRETO, fn);

  assert.equal(resultado.ok, true);
  assert.equal(llamadas.length, 1);
  const { url, init } = llamadas[0];
  assert.equal(REPO, "chocitagaming-art/mma-ingesta");
  assert.equal(
    url,
    "https://api.github.com/repos/chocitagaming-art/mma-ingesta/actions/workflows/refresh-upcoming.yml/dispatches",
  );
  assert.equal(init.method, "POST");
  // Never forzar_evento: that input is only for a human who saw a real drop.
  assert.deepEqual(JSON.parse(init.body), { ref: "main" });
  assert.equal(USER_AGENT, "MMAStatusBot/1.0 (+https://mmastatus.app)");
  assert.equal(init.headers["User-Agent"], USER_AGENT);
  assert.equal(init.headers.Authorization, `Bearer ${SECRETO}`);
  for (const [nombre, valor] of Object.entries(init.headers)) {
    assert.ok(!String(valor).includes("@"), `no email in headers: ${nombre}`);
  }
});

test("lista_blanca_impide_disparar_otro_workflow", async () => {
  const { fn, llamadas } = fetchFalso();
  for (const wf of ["live-event-loop.yml", "capture-live-samples.yml", "../x.yml"]) {
    const resultado = await dispararWorkflow(wf, SECRETO, fn);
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
  assert.match(lineas.error[0], /refresh-faceoffs\.yml.*HTTP 502/);
});

test("un_fallo_no_frena_a_los_demas", async () => {
  // Sunday 08:00Z, live-results answers 500: the rest goes out, the run is red.
  const { fn, llamadas } = fetchFalso({ [RESULTADOS]: 500 });
  await assert.rejects(
    despertarOFallar(utc("2026-12-06T08:00:00"), ENV, fn, logFalso()),
    /1 de 3 sin lanzar: live-results\.yml \(rechazado por GitHub \(HTTP 500\)\)/,
  );
  assert.deepEqual(
    llamadas.map((l) => l.url.split("/workflows/")[1].split("/")[0]),
    [CENTINELA, RESULTADOS, CONSOLIDAR],
  );
});

test("un_corte_de_red_tampoco_lanza_excepcion", async () => {
  const { fn } = fetchFalso({ [CAREOS]: "red", [PESAJES]: "tiempo" });
  const { log, error, lineas } = logFalso();

  const resultados = await despertar(utc("2026-12-04T16:00:00"), ENV, fn, { log, error });

  assert.deepEqual(resultados.map((r) => r.error), [undefined, "fallo de red", "sin respuesta a tiempo"]);
  assert.equal(lineas.error.length, 2);
});

test("sin_token_no_llama_a_github_y_lo_dice", async () => {
  const { fn, llamadas } = fetchFalso();
  const { log, error, lineas } = logFalso();

  const resultados = await despertar(utc("2026-12-01T06:00:00"), {}, fn, { log, error });

  assert.equal(llamadas.length, 0);
  assert.deepEqual(resultados.map((r) => r.ok), [false, false]);
  assert.match(lineas.error[0], /GITHUB_DISPATCH_TOKEN/);
});

test("token_con_bom_o_salto_de_linea_se_limpia_antes_de_github", async () => {
  // x-i11 (11-dic): `Get-Clipboard | wrangler secret put` stored the token
  // with a UTF-8 BOM in front and GitHub answered 401 to every dispatch.
  for (const sucio of [`﻿${SECRETO}`, `${SECRETO}\r\n`, ` ﻿${SECRETO} `.trim()]) {
    const { fn, llamadas } = fetchFalso();
    const resultados = await despertar(utc("2026-12-01T06:00:00"), { GITHUB_DISPATCH_TOKEN: sucio }, fn, logFalso());
    assert.deepEqual(resultados.map((r) => r.ok), [true, true]);
    assert.equal(llamadas[0].init.headers.Authorization, `Bearer ${SECRETO}`);
  }
});

test("token_que_solo_es_una_bom_cuenta_como_sin_token", async () => {
  const { fn, llamadas } = fetchFalso();
  const { log, error, lineas } = logFalso();
  const resultados = await despertar(utc("2026-12-01T06:00:00"), { GITHUB_DISPATCH_TOKEN: "﻿ \n" }, fn, { log, error });
  assert.equal(llamadas.length, 0);
  assert.deepEqual(resultados.map((r) => r.ok), [false, false]);
  assert.match(lineas.error[0], /GITHUB_DISPATCH_TOKEN/);
});

test("hueco_sin_nada_que_lanzar_no_llama_a_github", async () => {
  const { fn, llamadas } = fetchFalso();
  const resultados = await despertar(utc("2026-12-01T10:20:00"), ENV, fn, logFalso());
  assert.equal(llamadas.length, 0);
  assert.deepEqual(resultados, []);
});

test("el_token_nunca_sale_en_los_logs_ni_en_el_error", async () => {
  // Every failure path, each one with the credential inside the body or the
  // exception message (Codex, 9-dic): none may copy it anywhere.
  for (const respuesta of [401, 422, "red", "tiempo"]) {
    const { fn } = fetchFalso({ [CAREOS]: respuesta, [PESAJES]: respuesta });
    const { log, error, lineas } = logFalso();
    const resultados = await despertar(utc("2026-12-04T16:00:00"), ENV, fn, { log, error });
    for (const linea of [...lineas.info, ...lineas.error, ...resultados.map((r) => JSON.stringify(r))]) {
      assert.ok(!linea.includes(SECRETO), `${respuesta}: ${linea}`);
    }
    await assert.rejects(
      despertarOFallar(utc("2026-12-04T16:00:00"), ENV, fn, logFalso()),
      (e) => !e.message.includes(SECRETO),
    );
  }
});

test("despertarOFallar_prueba_todos_y_despues_falla", async () => {
  const { fn, llamadas } = fetchFalso({ [CAREOS]: 401 });
  await assert.rejects(
    despertarOFallar(utc("2026-12-04T16:00:00"), ENV, fn, logFalso()),
    /1 de 3 sin lanzar: refresh-faceoffs\.yml \(rechazado por GitHub \(HTTP 401\)\)/,
  );
  // The failure did not stop the weigh-ins.
  assert.equal(llamadas.length, 3);
});

test("despertarOFallar_en_verde_si_todo_entra", async () => {
  const { fn } = fetchFalso();
  const resultados = await despertarOFallar(utc("2026-12-09T06:00:00"), ENV, fn, logFalso());
  assert.deepEqual(resultados.map((r) => [r.workflow, r.ok]), [[CENTINELA, true], [CARTELERA, true]]);
});

async function conFetchGlobal(estado, cuerpo) {
  const llamadas = [];
  const original = globalThis.fetch;
  globalThis.fetch = async (url) => {
    llamadas.push(url);
    return new Response(null, { status: estado });
  };
  try {
    return await cuerpo(llamadas);
  } finally {
    globalThis.fetch = original;
  }
}

test("scheduled_usa_la_hora_del_cron_y_espera_al_trabajo", async () => {
  await conFetchGlobal(204, async (llamadas) => {
    const pendientes = [];
    const ctx = { waitUntil: (p) => pendientes.push(p) };
    const controller = { scheduledTime: utc("2026-12-01T06:00:00").getTime(), cron: "*/20 * * * *" };
    await callado(() => worker.scheduled(controller, ENV, ctx));
    // The dispatches first; the ping to Render apart, in its own waitUntil.
    assert.equal(pendientes.length, 2);
    await Promise.all(pendientes);
    assert.equal(llamadas.length, 2);
    assert.match(llamadas[0], /live-sentinel\.yml\/dispatches$/);
    assert.match(llamadas[1], /refresh-upcoming\.yml\/dispatches$/);
  });
});

test("scheduled_marca_el_cron_en_rojo_si_un_dispatch_falla", async () => {
  await conFetchGlobal(401, async () => {
    const pendientes = [];
    const ctx = { waitUntil: (p) => pendientes.push(p) };
    const controller = { scheduledTime: utc("2026-12-01T06:00:00").getTime(), cron: "*/20 * * * *" };
    const errores = console.error;
    console.error = () => {};
    try {
      await worker.scheduled(controller, ENV, ctx);
      await assert.rejects(pendientes[0], /refresh-upcoming\.yml/);
    } finally {
      console.error = errores;
    }
  });
});

// ------------------------------------------------- the ping to Render (sola-6)

// Invented host: the real one is a secret and this repo is public.
const SERVICIO = "https://servicio-de-prueba.example";
const ENV_PING = { ...ENV, PREDICTION_SERVICE_URL: SERVICIO };
const CRON_DISPAROS = "*/20 * * * *";

/** Runs `cuerpo` with console captured, and returns every line it printed. */
async function callado(cuerpo) {
  const { log, error } = console;
  const lineas = [];
  console.log = (...a) => lineas.push(a.join(" "));
  console.error = (...a) => lineas.push(a.join(" "));
  try {
    await cuerpo();
  } finally {
    console.log = log;
    console.error = error;
  }
  return lineas;
}

/**
 * One whole scheduled() run with a fake global fetch: `render` answers the ping
 * and `github` the dispatches. Returns the calls, the waitUntil results and the log.
 */
async function unCron(cron, iso, { env = ENV_PING, render, github } = {}) {
  const pings = [];
  const dispatches = [];
  const original = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    if (String(url).startsWith("https://api.github.com/")) {
      dispatches.push(url.split("/workflows/")[1].split("/")[0]);
      return new Response(null, { status: github ?? 204 });
    }
    pings.push({ url, init });
    return render ? render(url, init) : new Response('{"status":"ok"}', { status: 200 });
  };
  const pendientes = [];
  let estados;
  try {
    const lineas = await callado(async () => {
      const ctx = { waitUntil: (p) => pendientes.push(p) };
      await worker.scheduled({ scheduledTime: utc(iso).getTime(), cron }, env, ctx);
      estados = await Promise.allSettled(pendientes);
    });
    return { pings, dispatches, estados, lineas };
  } finally {
    globalThis.fetch = original;
  }
}

function excepcion(nombre) {
  return () => {
    const e = new Error(`could not reach ${SERVICIO}/health`);
    e.name = nombre;
    throw e;
  };
}

test("cron_de_ping_un_solo_get_a_health_y_ningun_dispatch", async () => {
  // At :10 and :50 planDeDisparos would give the sentinel and the watchdog; on
  // Saturday 00:10Z, four workflows. None may leave twice.
  for (const iso of ["2026-12-01T06:10:00", "2026-12-01T06:30:00", "2026-12-01T06:50:00",
    "2026-12-05T00:10:00"]) {
    const { pings, dispatches, estados } = await unCron(CRON_PING, iso);
    assert.deepEqual(dispatches, [], iso);
    assert.equal(pings.length, 1, iso);
    assert.deepEqual(estados.map((e) => e.status), ["fulfilled"], iso);
  }
  assert.deepEqual(planDeDisparos(utc("2026-12-01T06:10:00")), [CENTINELA, CARTELERA]);
});

test("cron_de_siempre_los_mismos_dispatches_mas_un_ping", async () => {
  for (const iso of ["2026-12-01T10:00:00", "2026-12-01T10:20:00", "2026-12-01T10:40:00",
    "2026-12-04T16:00:00", "2026-12-06T08:00:00"]) {
    const { pings, dispatches, estados } = await unCron(CRON_DISPAROS, iso);
    assert.deepEqual(dispatches, planDeDisparos(utc(iso)), iso);
    assert.equal(pings.length, 1, iso);
    assert.deepEqual(estados.map((e) => e.status), ["fulfilled", "fulfilled"], iso);
  }
});

test("ping_es_un_get_identificado_sin_credenciales_ni_deep", async () => {
  const { pings } = await unCron(CRON_DISPAROS, "2026-12-01T06:00:00");
  const { url, init } = pings[0];
  // Never ?deep=true: that one wakes Neon up and ate its quota in August.
  assert.equal(url, `${SERVICIO}/health`);
  assert.equal(init.method, "GET");
  assert.equal(init.redirect, "manual");
  assert.deepEqual(init.headers, { "User-Agent": USER_AGENT });
  assert.ok(init.signal instanceof AbortSignal);
  // A cold start takes ~55 s: the ping must outlast it.
  assert.ok(PING_TIMEOUT_MS >= 70_000 && PING_TIMEOUT_MS <= 90_000);
});

test("el_ping_pide_su_propio_plazo_y_no_el_de_github", async () => {
  // With the dispatches' 15 s, every ping to a sleeping Render would be cut short.
  const original = AbortSignal.timeout;
  const plazos = [];
  AbortSignal.timeout = (ms) => {
    plazos.push(ms);
    return new AbortController().signal;
  };
  try {
    const fn = async () => new Response(null, { status: 200 });
    await pingPrediccion({ PREDICTION_SERVICE_URL: SERVICIO }, fn, logFalso());
  } finally {
    AbortSignal.timeout = original;
  }
  assert.deepEqual(plazos, [PING_TIMEOUT_MS]);
});

test("un_ping_malo_no_pone_en_rojo_ni_frena_nada", async () => {
  const casos = [
    [() => new Response(`<html>${SERVICIO}</html>`, { status: 429 }), /HTTP 429/],
    [() => new Response(null, { status: 503 }), /HTTP 503/],
    [excepcion("TypeError"), /fallo de red/],
    [excepcion("TimeoutError"), /sin respuesta a tiempo/],
  ];
  for (const [render, esperado] of casos) {
    for (const cron of [CRON_DISPAROS, CRON_PING]) {
      const { pings, dispatches, estados, lineas } = await unCron(cron, "2026-12-04T16:00:00", { render });
      assert.deepEqual(dispatches, cron === CRON_PING ? [] : [CENTINELA, CAREOS, PESAJES]);
      assert.equal(pings.length, 1); // one try: the next ping is 10 min away
      for (const e of estados) assert.equal(e.status, "fulfilled");
      const suyas = lineas.filter((l) => l.includes("ping"));
      assert.equal(suyas.length, 1);
      assert.match(suyas[0], esperado);
      assert.match(suyas[0], /\d+ ms/);
    }
  }
});

test("un_ping_colgado_no_retrasa_los_disparos", { timeout: 2000 }, async () => {
  // Render takes its ~55 s: the dispatches must already be out, and done.
  let soltar;
  const colgado = new Promise((r) => { soltar = r; });
  const dispatches = [];
  const original = globalThis.fetch;
  globalThis.fetch = async (url) => {
    if (!String(url).startsWith("https://api.github.com/")) return colgado;
    dispatches.push(url);
    return new Response(null, { status: 204 });
  };
  try {
    await callado(async () => {
      const pendientes = [];
      const ctx = { waitUntil: (p) => pendientes.push(p) };
      await worker.scheduled({ scheduledTime: utc("2026-12-04T16:00:00").getTime(), cron: CRON_DISPAROS }, ENV_PING, ctx);
      await pendientes[0];
      assert.equal(dispatches.length, 3);
      soltar(new Response(null, { status: 200 }));
      assert.equal((await pendientes[1]).ok, true);
    });
  } finally {
    globalThis.fetch = original;
  }
});

test("un_ping_bueno_no_tapa_un_dispatch_fallido", async () => {
  const { pings, estados } = await unCron(CRON_DISPAROS, "2026-12-01T06:00:00", { github: 401 });
  assert.equal(pings.length, 1);
  assert.deepEqual(estados.map((e) => e.status), ["rejected", "fulfilled"]);
  assert.match(estados[0].reason.message, /2 de 2 sin lanzar/);
});

test("ping_bueno_deja_una_linea_con_http_y_milisegundos", async () => {
  const { log, error, lineas } = logFalso();
  const r = await pingPrediccion(ENV_PING, async () => new Response("{}", { status: 200 }), { log, error });
  assert.equal(r.ok, true);
  assert.equal(r.status, 200);
  assert.ok(Number.isInteger(r.ms) && r.ms >= 0);
  assert.equal(lineas.error.length, 0);
  assert.equal(lineas.info.length, 1);
  assert.match(lineas.info[0], /ping.*HTTP 200 en \d+ ms/);
});

test("ping_cancela_el_cuerpo_y_un_fallo_al_cancelar_no_importa", async () => {
  for (const revienta of [false, true]) {
    let cancelado = 0;
    const respuesta = {
      status: 200,
      body: { cancel: async () => { cancelado++; if (revienta) throw new Error(SERVICIO); } },
    };
    const r = await pingPrediccion(ENV_PING, async () => respuesta, logFalso());
    assert.equal(cancelado, 1);
    assert.equal(r.ok, true);
  }
});

test("ping_no_sigue_redirecciones_y_las_cuenta_como_fallo", async () => {
  let llamadas = 0;
  const { log, error, lineas } = logFalso();
  const r = await pingPrediccion(ENV_PING, async () => {
    llamadas++;
    return new Response(null, { status: 302, headers: { Location: "https://otro.example/" } });
  }, { log, error });
  assert.equal(llamadas, 1);
  assert.equal(r.ok, false);
  assert.equal(r.status, 302);
  assert.equal(r.error, "redirección");
  assert.match(lineas.error[0], /HTTP 302/);
  assert.ok(!lineas.error[0].includes("otro.example"));
});

test("sin_url_de_prediccion_se_dice_y_los_dispatches_salen_igual", async () => {
  for (const valor of [undefined, "", "\uFEFF \r\n"]) {
    const env = { ...ENV, PREDICTION_SERVICE_URL: valor };
    const { pings, dispatches, estados, lineas } = await unCron(CRON_DISPAROS, "2026-12-04T16:00:00", { env });
    assert.equal(pings.length, 0);
    assert.deepEqual(dispatches, [CENTINELA, CAREOS, PESAJES]);
    assert.deepEqual(estados.map((e) => e.status), ["fulfilled", "fulfilled"]);
    assert.equal(lineas.filter((l) => l.includes("falta el secreto PREDICTION_SERVICE_URL")).length, 1);
  }
  assert.equal((await pingPrediccion(undefined, async () => assert.fail(), logFalso())).error, "sin URL");
});

test("url_con_bom_espacios_o_barra_final_se_limpia", async () => {
  for (const sucia of [`\uFEFF${SERVICIO}`, `${SERVICIO}/\r\n`, ` \uFEFF${SERVICIO}// `]) {
    const urls = [];
    const env = { PREDICTION_SERVICE_URL: sucia };
    const r = await pingPrediccion(env, async (url) => {
      urls.push(url);
      return new Response(null, { status: 200 });
    }, logFalso());
    assert.equal(r.ok, true);
    assert.deepEqual(urls, [`${SERVICIO}/health`]);
  }
});

test("url_que_no_es_https_limpio_no_se_llama", async () => {
  for (const mala of ["http://servicio-de-prueba.example", "servicio-de-prueba.example",
    "https://", `${SERVICIO}/?deep=true`, `${SERVICIO}/#x`, "https://u:p@servicio-de-prueba.example"]) {
    const { log, error, lineas } = logFalso();
    const r = await pingPrediccion({ PREDICTION_SERVICE_URL: mala }, async () => assert.fail("no fetch"), { log, error });
    assert.deepEqual(r, { ok: false, error: "URL no válida" });
    assert.equal(lineas.error.length, 1);
    assert.ok(!lineas.error[0].includes("servicio-de-prueba"), lineas.error[0]);
  }
});

test("la_url_del_servicio_nunca_sale_en_los_logs", async () => {
  const respuestas = [
    undefined,
    () => new Response(SERVICIO, { status: 429 }),
    () => new Response(null, { status: 301, headers: { Location: SERVICIO } }),
    excepcion("TypeError"),
    excepcion("TimeoutError"),
  ];
  for (const render of respuestas) {
    const { estados, lineas } = await unCron(CRON_DISPAROS, "2026-12-01T06:00:00", { render });
    assert.ok(lineas.some((l) => l.includes("ping")));
    for (const linea of [...lineas, JSON.stringify(estados)]) {
      assert.ok(!linea.includes("servicio-de-prueba"), linea);
      assert.ok(!linea.includes(SECRETO), linea);
    }
  }
});

test("los_dos_crons_de_wrangler_y_un_hueco_cada_10_min", () => {
  const toml = readFileSync(new URL("./wrangler.toml", import.meta.url), "utf8");
  const lineas = toml.split(/\r?\n/).filter((l) => /^\s*crons\s*=/.test(l));
  assert.equal(lineas.length, 1);
  const crons = JSON.parse(lineas[0].split("=")[1]);
  // Character by character: scheduled() compares controller.cron with CRON_PING.
  assert.deepEqual(crons, [CRON_DISPAROS, CRON_PING]);

  const minutos = crons.flatMap((cron) => {
    const [minuto, ...resto] = cron.split(" ");
    assert.deepEqual(resto, ["*", "*", "*", "*"]);
    if (!minuto.startsWith("*/")) return minuto.split(",").map(Number);
    const paso = Number(minuto.slice(2));
    return Array.from({ length: 60 / paso }, (_, i) => i * paso);
  });
  assert.deepEqual(minutos.sort((a, b) => a - b), [0, 10, 20, 30, 40, 50]);
});

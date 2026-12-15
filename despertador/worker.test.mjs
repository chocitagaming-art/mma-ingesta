// Tests for the wake-up Worker. Run with: node --test despertador/
// No network: every test that dispatches uses a fake fetch.
import { test } from "node:test";
import assert from "node:assert/strict";

import worker, {
  PERMITIDOS,
  REPO,
  USER_AGENT,
  despertar,
  despertarOFallar,
  dispararWorkflow,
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
    [RESULTADOS]: 99, [CONSOLIDAR]: 4, [ARBITROS]: 1, [BONUS]: 1, [CUOTAS]: 7,
    [RANKINGS]: 2, [CENTINELA]: 168, [VIGILANTE]: 168,
  });
  assert.equal(Object.values(cuenta).reduce((a, b) => a + b), 505);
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
    await worker.scheduled(controller, ENV, ctx);
    assert.equal(pendientes.length, 1);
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

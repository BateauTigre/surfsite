import test from 'node:test';
import assert from 'node:assert/strict';
import { SPOTS } from '../js/data/spots.js';
import { forecastPoints, loadWeight, extendedParams, fetchForecasts, SHARE_KM, FORECAST_DAYS, RELAY_FROM_DAY, EXT_MODEL } from '../js/lib/api.js';
import { distanceKm } from '../js/lib/geo.js';
import { buildModel } from '../js/lib/process.js';
import { marineResponse, weatherResponse } from './fixtures.js';

test('points de prévision partagés : chaque spot une fois, à moins de SHARE_KM', () => {
  const points = forecastPoints(SPOTS);
  const seen = points.flatMap((p) => p.spots.map((s) => s.id));
  assert.equal(seen.length, SPOTS.length);
  assert.equal(new Set(seen).size, SPOTS.length);
  for (const p of points) {
    for (const s of p.spots) assert.ok(distanceKm(s.lat, s.lon, p.lat, p.lon) <= SHARE_KM + 1e-9, `${s.id} trop loin de son point`);
  }
  assert.ok(points.length < SPOTS.length, 'des spots voisins partagent un point');
});

test('un chargement complet reste loin du quota Open-Meteo (600 appels/minute)', () => {
  const weight = loadWeight(forecastPoints(SPOTS).length);
  assert.ok(weight < 450, `poids ${weight.toFixed(0)}`);
});

test('relais GFS-Wave : seulement les derniers jours, sauf en secours', () => {
  const p = extendedParams({ today: '2026-11-28' });
  assert.equal(p.start_date, '2026-12-05');
  assert.equal(p.end_date, '2026-12-12');
  assert.equal(p.forecast_days, undefined);
  const full = extendedParams({ full: true, today: '2026-11-28' });
  assert.equal(full.forecast_days, FORECAST_DAYS);
  assert.equal(full.start_date, undefined);
  // Passage à l'année suivante.
  assert.equal(extendedParams({ today: '2026-12-28' }).end_date, '2027-01-11');
});

test('sans météo ni modèle principal, l\'axe de temps commence quand même aujourd\'hui', () => {
  const spots = SPOTS.filter((s) => s.id === 'la-torche');
  const relay = marineResponse({ days: FORECAST_DAYS });
  const from = RELAY_FROM_DAY * 24;
  for (const k of Object.keys(relay.hourly)) relay.hourly[k] = relay.hourly[k].slice(from);
  const model = buildModel(spots, {
    weather: new Map(), marine: new Map(), extended: new Map([['la-torche', relay]]),
    fetchedAt: Date.now(), stale: false, errors: [], marineDays: 10,
  });
  assert.equal(model.days.length, FORECAST_DAYS);
  assert.equal(model.days[0].short, 'Auj.');
  const t = model.spots.get('la-torche');
  assert.equal(t.daily[2].available, false);
  assert.ok(t.daily[RELAY_FROM_DAY + 1].available, 'le relais remplit la fin de l\'horizon');
});

// Faux serveur Open-Meteo : `marine` décide de la réponse du modèle principal.
async function withFakeApi(marine, fn) {
  const calls = [];
  const orig = globalThis.fetch;
  globalThis.fetch = async (url) => {
    const u = new URL(url);
    calls.push(u);
    const n = u.searchParams.get('latitude').split(',').length;
    const isMarine = u.host.startsWith('marine-api');
    const isRelay = u.searchParams.get('models') === EXT_MODEL;
    if (isMarine && !isRelay) {
      const r = marine();
      if (r) return r;
    }
    const one = isMarine ? marineResponse({ days: 15 }) : weatherResponse();
    return new Response(JSON.stringify(Array(n).fill(one)), { status: 200 });
  };
  try {
    return await fn(calls);
  } finally {
    globalThis.fetch = orig;
  }
}

const fullRelay = (calls) => calls.filter((u) => u.searchParams.get('models') === EXT_MODEL && u.searchParams.has('forecast_days'));

test('modèle principal refusé (erreur HTTP) : le relais est redemandé sur 15 jours', async () => {
  const spots = SPOTS.slice(0, 30);
  await withFakeApi(() => new Response(JSON.stringify({ error: true, reason: 'panne' }), { status: 500 }), async (calls) => {
    const fetched = await fetchForecasts(spots, { force: true });
    assert.equal(fetched.marine.size, 0);
    assert.equal(fetched.extended.size, spots.length);
    assert.ok(fullRelay(calls).length > 0);
  });
});

test('coupure réseau ou quota : pas de relance inutile du relais', async () => {
  const spots = SPOTS.slice(0, 30);
  await withFakeApi(() => { throw new TypeError('fetch failed'); }, async (calls) => {
    await fetchForecasts(spots, { force: true });
    assert.equal(fullRelay(calls).length, 0);
  });
  await withFakeApi(() => new Response(JSON.stringify({ error: true, reason: 'Minutely API request limit exceeded' }), { status: 429 }), async (calls) => {
    await fetchForecasts(spots, { force: true });
    assert.equal(fullRelay(calls).length, 0);
  });
});

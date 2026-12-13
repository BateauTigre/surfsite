// Client Open-Meteo : prévisions marines (houle, marée, eau) + météo (vent, air, ciel).
// Les spots voisins partagent un même point de prévision, les points sont envoyés par lots
// (plusieurs coordonnées par requête) et les réponses sont gardées en cache dans le
// navigateur pour ménager le quota gratuit (600 appels/minute, 5 000/heure, 10 000/jour
// par adresse IP ; un appel « pèse » lieux × jours/14 × variables/10).

import { TZ, localParts, todayKey } from './time.js';
import { distanceKm } from './geo.js';

export const MARINE_URL = 'https://marine-api.open-meteo.com/v1/marine';
export const WEATHER_URL = 'https://api.open-meteo.com/v1/forecast';
export const FORECAST_DAYS = 15;
// Horizon du modèle marin principal (Météo-France MFWAM) : inutile de demander plus.
export const MARINE_DAYS = 10;
// Le relais GFS-Wave n'est demandé qu'à partir de ce jour (0 = aujourd'hui).
export const RELAY_FROM_DAY = 7;
// Spots plus proches que ça : même point de prévision (les mailles des modèles font 1 à 25 km).
export const SHARE_KM = 4;
// Port de référence des coefficients de marée (SHOM) : Brest, point en mer à l'entrée du goulet.
export const TIDE_REF = { lat: 48.345, lon: -4.585 };

export const MARINE_HOURLY = [
  'wave_height', 'wave_direction', 'wave_period',
  'swell_wave_height', 'swell_wave_direction', 'swell_wave_period', 'swell_wave_peak_period',
  'wind_wave_height', 'wind_wave_direction', 'wind_wave_period',
  'sea_level_height_msl', 'sea_surface_temperature',
];
// Le modèle marin par défaut (Météo-France MFWAM) s'arrête vers 9-10 jours. Pour couvrir
// les 15 jours, la houle des heures manquantes vient du modèle NOAA GFS-Wave (16 jours).
export const EXT_MODEL = 'ncep_gfswave025';
export const EXT_HOURLY = [
  'wave_height', 'wave_direction', 'wave_period',
  'swell_wave_height', 'swell_wave_direction', 'swell_wave_period', 'swell_wave_peak_period',
  'wind_wave_height', 'wind_wave_direction', 'wind_wave_period',
];
export const WEATHER_HOURLY = ['wind_speed_10m', 'wind_direction_10m', 'wind_gusts_10m', 'temperature_2m', 'weather_code'];
export const WEATHER_DAILY = ['sunrise', 'sunset'];

const BATCH_SIZE = 25;
const CONCURRENCY = 6; // toutes les requêtes météo partent ensemble : un hôte lent ne bloque pas les autres
const CACHE_NAME = 'surfsite-forecast-v1';
const TIMEOUT_MS = 12_000;
export const MAX_AGE_MS = 45 * 60 * 1000;

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

function chunk(list, size) {
  const out = [];
  for (let i = 0; i < list.length; i += size) out.push(list.slice(i, i + size));
  return out;
}

export function buildUrl(base, spots, params) {
  const p = new URLSearchParams();
  p.set('latitude', spots.map((s) => s.lat.toFixed(4)).join(','));
  p.set('longitude', spots.map((s) => s.lon.toFixed(4)).join(','));
  for (const [k, v] of Object.entries(params)) p.set(k, String(v));
  return `${base}?${p.toString()}`;
}

function weatherParams() {
  return {
    hourly: WEATHER_HOURLY.join(','),
    daily: WEATHER_DAILY.join(','),
    timezone: TZ,
    timeformat: 'unixtime',
    forecast_days: FORECAST_DAYS,
    wind_speed_unit: 'kmh',
  };
}

function marineParams(days) {
  return {
    hourly: MARINE_HOURLY.join(','),
    timezone: TZ,
    timeformat: 'unixtime',
    forecast_days: days,
    cell_selection: 'sea',
  };
}

function addDays(key, n) {
  const d = new Date(`${key}T12:00:00Z`);
  d.setUTCDate(d.getUTCDate() + n);
  return d.toISOString().slice(0, 10);
}

/**
 * Relais GFS-Wave : seulement les jours où le modèle principal risque de manquer
 * (à partir du 8e), sauf `full` : tout l'horizon, quand le modèle principal a échoué.
 */
export function extendedParams({ full = false, today = todayKey() } = {}) {
  const span = full
    ? { forecast_days: FORECAST_DAYS }
    : { start_date: addDays(today, RELAY_FROM_DAY), end_date: addDays(today, FORECAST_DAYS - 1) };
  return {
    hourly: EXT_HOURLY.join(','),
    models: EXT_MODEL,
    timezone: TZ,
    timeformat: 'unixtime',
    ...span,
    cell_selection: 'sea',
  };
}

/**
 * Regroupe les spots proches (moins de SHARE_KM) sur un même point de prévision : deux spots
 * voisins tombent de toute façon dans la même maille des modèles. Chaque spot garde ses propres
 * réglages (orientation, fenêtre de houle, vent offshore) pour le calcul de sa note.
 */
export function forecastPoints(spots, shareKm = SHARE_KM) {
  const points = [];
  for (const spot of spots) {
    let best = null;
    let bestKm = Infinity;
    for (const p of points) {
      const km = distanceKm(spot.lat, spot.lon, p.lat, p.lon);
      if (km < bestKm) {
        bestKm = km;
        best = p;
      }
    }
    if (best && bestKm <= shareKm) best.spots.push(spot);
    else points.push({ lat: spot.lat, lon: spot.lon, spots: [spot] });
  }
  return points;
}

/** Poids d'un chargement complet en « appels » Open-Meteo (pour rester loin des quotas). */
export function loadWeight(nPoints) {
  const w = (days, vars) => nPoints * (days / 14) * (vars / 10);
  return (
    w(FORECAST_DAYS, WEATHER_HOURLY.length + WEATHER_DAILY.length) +
    w(MARINE_DAYS, MARINE_HOURLY.length) +
    w(FORECAST_DAYS - RELAY_FROM_DAY, EXT_HOURLY.length)
  );
}

async function openCache() {
  try {
    if (typeof caches === 'undefined') return null;
    return await caches.open(CACHE_NAME);
  } catch {
    return null;
  }
}

function sameLocalDay(a, b) {
  return localParts(new Date(a)).key === localParts(new Date(b)).key;
}

async function readCache(cache, url) {
  if (!cache) return null;
  try {
    const hit = await cache.match(url);
    if (!hit) return null;
    const time = Number(hit.headers.get('x-surfsite-time')) || 0;
    return { data: await hit.json(), time };
  } catch {
    return null;
  }
}

/** fetch avec délai maximal : une connexion qui pend ne doit pas bloquer la page. */
async function fetchWithTimeout(url) {
  const ctrl = typeof AbortController === 'function' ? new AbortController() : null;
  const timer = ctrl ? setTimeout(() => ctrl.abort(), TIMEOUT_MS) : null;
  try {
    return await fetch(url, ctrl ? { signal: ctrl.signal } : undefined);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

/** Une coupure réseau ou un délai dépassé : on retente une fois. */
async function download(url) {
  try {
    return await fetchWithTimeout(url);
  } catch {
    await new Promise((resolve) => setTimeout(resolve, 800));
    return fetchWithTimeout(url);
  }
}

async function fetchJson(url, cache, force) {
  const cached = await readCache(cache, url);
  const now = Date.now();
  if (!force && cached && now - cached.time < MAX_AGE_MS && sameLocalDay(cached.time, now)) {
    return { ...cached, fromCache: true };
  }
  try {
    const res = await download(url);
    const text = await res.text();
    let data = null;
    try {
      data = JSON.parse(text);
    } catch {
      throw new ApiError(`Réponse illisible (HTTP ${res.status})`, res.status);
    }
    if (!res.ok || (data && data.error)) throw new ApiError(data?.reason || `HTTP ${res.status}`, res.status);
    if (cache) {
      const stored = new Response(text, { headers: { 'content-type': 'application/json', 'x-surfsite-time': String(now) } });
      cache.put(url, stored).catch(() => {});
    }
    return { data, time: now, fromCache: false };
  } catch (err) {
    // Hors ligne ou quota dépassé : on se rabat sur la dernière réponse du jour.
    if (cached && sameLocalDay(cached.time, now)) return { ...cached, fromCache: true, stale: true, error: err };
    throw err;
  }
}

async function runPool(tasks, limit, onDone) {
  const results = new Array(tasks.length);
  let next = 0;
  async function worker() {
    while (next < tasks.length) {
      const i = next++;
      try {
        results[i] = { ok: true, value: await tasks[i]() };
      } catch (error) {
        results[i] = { ok: false, error };
      }
      onDone?.();
    }
  }
  await Promise.all(Array.from({ length: Math.min(limit, tasks.length) }, worker));
  return results;
}

const asList = (data) => (Array.isArray(data) ? data : [data]);

/**
 * Télécharge les prévisions de tous les spots.
 * Renvoie { weather, marine, extended : Map(id du spot → réponse), tideRef (hauteurs à Brest),
 * points, fetchedAt, stale, errors, marineDays }. Les spots d'un même point de prévision partagent la même réponse.
 */
export async function fetchForecasts(spots, { force = false, onProgress } = {}) {
  const cache = await openCache();
  const points = forecastPoints(spots);
  const groups = chunk(points, BATCH_SIZE);
  let marineDays = MARINE_DAYS;
  const KINDS = ['weather', 'marine', 'extended'];
  const total = groups.length * KINDS.length;
  let done = 0;
  const tick = () => onProgress?.(++done, total);

  const marineTask = (g) => async () => {
    const days = marineDays;
    try {
      return await fetchJson(buildUrl(MARINE_URL, g, marineParams(days)), cache, force);
    } catch (err) {
      // Si l'horizon demandé est refusé, on retente sur l'horizon maximal historique (8 jours).
      const refused = err instanceof ApiError && err.status === 400 && /forecast_days|out of allowed range/i.test(err.message);
      if (refused && days !== 8) {
        marineDays = 8;
        return fetchJson(buildUrl(MARINE_URL, g, marineParams(8)), cache, force);
      }
      throw err;
    }
  };
  const weatherTask = (g) => () => fetchJson(buildUrl(WEATHER_URL, g, weatherParams()), cache, force);
  const extendedTask = (g, full = false) => () => fetchJson(buildUrl(MARINE_URL, g, extendedParams({ full })), cache, force);

  // Hauteur d'eau à Brest pour les coefficients de marée (1 lieu, 1 variable : poids négligeable).
  const tideRefPromise = fetchJson(
    buildUrl(MARINE_URL, [TIDE_REF], { hourly: 'sea_level_height_msl', timezone: TZ, timeformat: 'unixtime', forecast_days: MARINE_DAYS, cell_selection: 'sea' }),
    cache, force,
  ).then((r) => asList(r.data)[0] ?? null).catch(() => null);

  const tasks = [];
  for (const g of groups) tasks.push(weatherTask(g), marineTask(g), extendedTask(g));
  const results = await runPool(tasks, CONCURRENCY, tick);

  const maps = { weather: new Map(), marine: new Map(), extended: new Map() };
  const { weather, marine, extended } = maps;
  const errors = [];
  let fetchedAt = Infinity;
  let stale = false;
  const store = (g, kind, r) => {
    if (!r.ok) {
      errors.push({ kind, error: r.error });
      return;
    }
    const { data, time, stale: s } = r.value;
    fetchedAt = Math.min(fetchedAt, time);
    stale = stale || Boolean(s);
    const list = asList(data);
    g.forEach((point, i) => {
      if (!list[i]) return;
      for (const spot of point.spots) maps[kind].set(spot.id, list[i]);
    });
  };
  results.forEach((r, k) => store(groups[Math.floor(k / KINDS.length)], KINDS[k % KINDS.length], r));

  // Lots dont le modèle principal a été refusé (erreur HTTP, hors quota) : le relais est redemandé
  // sur les 15 jours pour garder la houle. Pas après une coupure réseau ou un quota atteint : le
  // relais passe par le même serveur, on attendrait pour rien.
  const MARINE = KINDS.indexOf('marine');
  const refused = (r) => !r.ok && r.error instanceof ApiError && r.error.status && r.error.status !== 429;
  const orphans = groups.filter((g, gi) => refused(results[gi * KINDS.length + MARINE]));
  if (orphans.length) {
    const retried = await runPool(orphans.map((g) => extendedTask(g, true)), CONCURRENCY);
    retried.forEach((r, k) => store(orphans[k], 'extended', r));
  }

  if (!weather.size && !marine.size && !extended.size) {
    const first = errors[0]?.error;
    throw first instanceof ApiError ? first : new ApiError(first?.message || 'Prévisions indisponibles');
  }
  const tideRef = await tideRefPromise;
  return {
    weather, marine, extended, tideRef, points: points.length,
    fetchedAt: Number.isFinite(fetchedAt) ? fetchedAt : Date.now(), stale, errors, marineDays,
  };
}

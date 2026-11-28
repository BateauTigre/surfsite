"""Vérification du site dans un vrai navigateur, avec les vraies données et la vraie carte.

Lancée par GitHub Actions (.github/workflows/verifications.yml) :
    python tests/live/navigateur.py http://127.0.0.1:8000/ captures

Charge l'accueil et des fiches spot sur ordinateur et sur mobile, vérifie le top 10,
les 15 jours, une pastille par spot sur la carte, les erreurs de console et les requêtes
en échec, contrôle la position de chaque spot par rapport à la mer sur le vrai fond de
carte, et enregistre des captures d'écran dans le dossier de sortie.
"""
import json
import os
import shutil
import sys
import time
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

ON_CI = bool(os.environ.get("GITHUB_ACTIONS"))
ZOOM_SPOTS = ["la-nord", "la-torche", "cote-des-basques", "etretat"]
SPOT_COUNT = "import(new URL('js/data/spots.js', location.href).href).then((m) => m.SPOTS.length)"
# Services extérieurs annoncés dans mentions-legales.html : tout autre domaine contacté doit y être ajouté.
EXPECTED_HOSTS = ("open-meteo.com", "openfreemap.org")

# Position de chaque spot sur le vrai fond de carte (OpenFreeMap, polygones de mer d'OpenStreetMap) :
# zoom 13 sur le spot, puis recherche de la mer (ou de la terre, pour un spot en mer) sur des cercles
# de plus en plus grands autour du point. Un spot doit être au bord de l'eau.
POSITION_PROBE = """
async ({ maxMs }) => {
  const map = window.surfsiteMap;
  if (!map) return { error: 'carte non exposée (paramètre ?verif)' };
  const { SPOTS } = await import(new URL('js/data/spots.js', location.href).href);
  const layers = map.getStyle().layers.filter((l) => l.type === 'fill' && l['source-layer'] === 'water').map((l) => l.id);
  if (!layers.length) return { error: 'couche « water » absente du style' };
  const canvas = map.getCanvas();
  const W = canvas.clientWidth;
  const H = canvas.clientHeight;
  const idle = () => new Promise((resolve) => {
    const timer = setTimeout(resolve, 8000);
    map.once('idle', () => { clearTimeout(timer); resolve(); });
  });
  const kind = (lng, lat) => {
    const p = map.project([lng, lat]);
    if (p.x < 2 || p.y < 2 || p.x > W - 2 || p.y > H - 2) return 'hors-cadre';
    const f = map.queryRenderedFeatures([p.x, p.y], { layers });
    if (!f.length) return 'terre';
    return f.some((x) => x.properties.class === 'ocean') ? 'mer' : 'eau';
  };
  const offset = (lat, lon, d, deg) => {
    const b = (deg * Math.PI) / 180;
    const R = 6371000;
    return [
      lon + ((d * Math.sin(b)) / (R * Math.cos((lat * Math.PI) / 180))) * (180 / Math.PI),
      lat + ((d * Math.cos(b)) / R) * (180 / Math.PI),
    ];
  };
  const RADII = [25, 50, 80, 120, 170, 230, 300, 400, 500, 650, 800, 1000, 1250, 1500, 2000];
  const DIRS = 24;
  const t0 = performance.now();
  const out = [];
  for (const s of SPOTS) {
    if (performance.now() - t0 > maxMs) break;
    map.jumpTo({ center: [s.lon, s.lat], zoom: 13 });
    await idle();
    const here = kind(s.lon, s.lat);
    const want = here === 'mer' ? 'terre' : 'mer';
    let hit = null;
    for (const r of RADII) {
      for (let k = 0; k < DIRS && !hit; k++) {
        const deg = (360 / DIRS) * k;
        const [lng, lat] = offset(s.lat, s.lon, r, deg);
        if (kind(lng, lat) === want) hit = { r, deg };
      }
      if (hit) break;
    }
    // Point de côte le plus proche : on avance tous les 20 m dans 60 directions, puis on affine.
    let shore = null;
    if (hit) {
      for (let deg = 0; deg < 360; deg += 6) {
        let prev = 0;
        for (let d = 20; d <= hit.r + 60; d += 20) {
          const [lng, lat] = offset(s.lat, s.lon, d, deg);
          if (kind(lng, lat) === want) {
            let lo = prev;
            let hi = d;
            for (let it = 0; it < 4; it++) {
              const mid = (lo + hi) / 2;
              const [ml, ma] = offset(s.lat, s.lon, mid, deg);
              if (kind(ml, ma) === want) hi = mid;
              else lo = mid;
            }
            if (!shore || hi < shore.d) {
              const [sl, sa] = offset(s.lat, s.lon, hi, deg);
              shore = { d: Math.round(hi), deg, lat: +sa.toFixed(5), lon: +sl.toFixed(5) };
            }
            break;
          }
          prev = d;
        }
      }
    }
    out.push({
      id: s.id, name: s.name, large: (s.hazards || []).includes('large'), here,
      dist: shore ? shore.d : hit ? hit.r : null, shore,
    });
  }
  return { total: SPOTS.length, out };
}
"""


class OpenMeteoDown(Exception):
    """Accueil sans prévisions parce qu'Open-Meteo ne répond pas (ou refuse : quota) depuis GitHub."""


class SiteBroken(Exception):
    """Accueil sans prévisions pour une autre raison : un vrai problème du site."""


def judge_position(r):
    """Message si le spot n'est pas au bord de l'eau, avec sa gravité ; None sinon."""
    if r["large"]:  # récif au large (Belharra) : en mer par définition
        return None
    d = r["dist"]
    far = "plus de 2 km" if d is None else f"{d} m"
    shore = r.get("shore")
    hint = f" (côte vers {shore['lat']}, {shore['lon']})" if shore else ""
    if r["here"] == "mer":
        if d is None or d > 1200:
            return ("error" if d is None else "warning", f"{r['name']} ({r['id']}) : en mer, côte à {far}{hint}")
        return None
    if d is None or d > 500:
        where = "sur un plan d'eau intérieur" if r["here"] == "eau" else "dans les terres"
        return ("error" if d is None else "warning", f"{r['name']} ({r['id']}) : {where}, mer à {far}{hint}")
    return None


def annotate(kind, title, message):
    text = str(message).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::{kind} title={title}::{text}" if ON_CI else f"\n[{kind}] {title}\n{message}", flush=True)


def main(base, out, prepare=None, executable=None):
    os.makedirs(out, exist_ok=True)
    report = {"console": [], "probe_console": [], "network": [], "failed": [], "checks": {}, "problems": []}
    tiles = {"ok": 0, "ko": 0}
    hosts = set()
    phase = {"probe": False}

    def shot(page, name, **kw):
        page.screenshot(path=os.path.join(out, f"{name}.png"), **kw)

    def on_console(m):
        if m.type not in ("error", "warning"):
            return
        # Pendant le contrôle des positions, la carte visite 200 endroits : ses avertissements de
        # style (propres au fond de carte) sont notés à part.
        if phase["probe"] and m.type == "warning":
            report["probe_console"].append(m.text)
            return
        url = (m.location or {}).get("url", "")
        # Coupure réseau entre GitHub et Open-Meteo, ou quota de l'adresse IP du serveur GitHub
        # atteint (HTTP 429, adresse partagée avec d'autres projets) : pas un défaut du site, qui
        # affiche alors un bandeau et les données disponibles. Les autres erreurs HTTP comptent.
        transient = m.text.startswith("Failed to load resource: net::") or "status of 429" in m.text
        if transient and "open-meteo.com" in url:
            report["network"].append(f"{m.text} ({url[:90]})")
            return
        report["console"].append(f"{m.type}: {m.text}")

    def watch(page):
        page.on("console", on_console)
        page.on("pageerror", lambda e: report["console"].append(f"pageerror: {e}"))
        # Les tuiles annulées pendant un zoom (net::ERR_ABORTED) sont normales.
        page.on("requestfailed", lambda r: None if "ERR_ABORTED" in (r.failure or "") else report["failed"].append(f"{r.url[:140]} ({r.failure})"))

        def on_response(r):
            if "openfreemap.org" in r.url:
                tiles["ok" if r.status < 400 else "ko"] += 1
            elif r.status >= 400:
                report["failed"].append(f"{r.url[:140]} (HTTP {r.status})")

        page.on("response", on_response)
        page.on("request", lambda r: hosts.add(urlparse(r.url).hostname or ""))

    def check(name, ok, detail=""):
        report["checks"][name] = {"ok": bool(ok), "detail": detail}
        if not ok:
            report["problems"].append(f"{name} : {detail}")

    def wait_home(page):
        t0 = time.time()
        page.wait_for_selector("#top10-list .rank-item, #banner .is-error", timeout=150_000)
        if page.query_selector("#top10-list .rank-item") is None:
            text = page.inner_text("#banner").replace("\n", " ").strip()
            # Messages du site quand le service de prévision ne répond pas ou refuse (quota).
            if "service" in text:
                raise OpenMeteoDown(text)
            check("Accueil", False, text or "aucune prévision affichée")
            raise SiteBroken(text)
        return time.time() - t0

    def wait_map(page):
        try:
            page.wait_for_selector(".maplibregl-canvas, .map-fallback", timeout=60_000)
            page.wait_for_load_state("networkidle", timeout=30_000)
        except Exception:
            pass
        page.wait_for_timeout(1500)

    incomplete = None
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                executable_path=executable or shutil.which("google-chrome") or shutil.which("chromium"),
                args=["--enable-unsafe-swiftshader", "--use-angle=swiftshader", "--ignore-gpu-blocklist"],
            )

            # ── Ordinateur ──
            ctx = browser.new_context(viewport={"width": 1440, "height": 1400}, locale="fr-FR", timezone_id="Europe/Paris")
            if prepare:
                prepare(ctx)
            page = ctx.new_page()
            watch(page)
            page.goto(base, wait_until="domcontentloaded")
            elapsed = wait_home(page)
            wait_map(page)

            names = page.eval_on_selector_all("#top10-list .rank-name", "els => els.map(e => e.textContent.trim())")
            status = page.inner_text("#status-text")
            banner = page.evaluate("(() => { const b = document.querySelector('#banner'); return b && !b.hidden ? b.innerText.trim() : ''; })()")
            chips = page.eval_on_selector_all("#day-picker .day-chip", "els => els.length")
            markers = page.eval_on_selector_all(".marker", "els => els.length")
            expected = page.evaluate(SPOT_COUNT)
            canvas = page.query_selector(".maplibregl-canvas") is not None
            fallback = page.query_selector(".map-fallback")

            check("Top 10", len(names) == 10, f"{len(names)} spots, affiché en {elapsed:.1f} s")
            check("Statut", "Mis à jour" in status, status)
            check("15 jours", chips == 15, f"{chips} jours")
            check("Carte", canvas and not fallback, fallback.inner_text() if fallback else "MapLibre chargé")
            check("Pastilles", markers == expected, f"{markers} pastilles pour {expected} spots")
            check("Fond de carte", tiles["ok"] > 0 and tiles["ko"] == 0, f"{tiles['ok']} réponses OpenFreeMap, {tiles['ko']} en erreur")
            if banner:
                report["checks"]["Bandeau"] = {"ok": True, "detail": banner}
            legal_link = page.query_selector(".site-footer a[href='mentions-legales.html']")
            check("Lien vers les mentions légales", legal_link is not None, "dans le pied de page" if legal_link else "absent")
            shot(page, "01-accueil", full_page=True)

            # Fenêtre d'info d'une pastille.
            if markers:
                page.locator(".marker[data-id='la-torche']").click(force=True)
                page.wait_for_timeout(600)
                popup = page.query_selector(".maplibregl-popup")
                check("Fenêtre de la carte", popup is not None, popup.inner_text().replace("\n", " · ")[:120] if popup else "absente")
                page.locator("#map").screenshot(path=os.path.join(out, "02-carte-fenetre.png"))

            # Zoom sur quelques spots pour vérifier leur position par rapport à la côte.
            if canvas and markers:
                for sid in ZOOM_SPOTS:
                    page.reload(wait_until="domcontentloaded")
                    wait_home(page)
                    wait_map(page)
                    box = page.locator(f".marker[data-id='{sid}']").bounding_box()
                    if not box:
                        check(f"Zoom {sid}", False, "pastille introuvable")
                        continue
                    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    for _ in range(9):
                        page.mouse.wheel(0, -480)
                        page.wait_for_timeout(260)
                    try:
                        page.wait_for_load_state("networkidle", timeout=15_000)
                    except Exception:
                        pass
                    page.wait_for_timeout(1500)
                    zoom = page.get_attribute("#map", "data-zoom")
                    check(f"Zoom {sid}", zoom == "near", f"niveau {zoom}")
                    page.locator("#map").screenshot(path=os.path.join(out, f"03-zoom-{sid}.png"))

            # Fiche spot, vues heure par heure et 15 jours.
            page.goto(base + "#/spot/la-nord", wait_until="domcontentloaded")
            page.wait_for_selector(".spot-page h1", timeout=60_000)
            page.wait_for_timeout(800)
            cols = page.eval_on_selector_all(".fc-table thead th", "els => els.length")
            tide = page.query_selector(".card svg path") is not None
            check("Fiche spot", cols > 5, f"{cols} colonnes, courbe de marée {'oui' if tide else 'non'}")
            shot(page, "04-fiche-la-nord", full_page=True)
            page.click("[data-mode='week']")
            page.wait_for_timeout(400)
            shot(page, "05-fiche-15-jours")

            # Recherche.
            page.fill("#search-input", "hossegor")
            page.wait_for_selector("#search-results [role=option]", timeout=5_000)
            found = page.eval_on_selector_all("#search-results [role=option]", "els => els.length")
            check("Recherche", found > 0, f"{found} résultats pour « hossegor »")

            # Position de chaque spot par rapport à la mer, sur le vrai fond de carte.
            if canvas and markers and tiles["ko"] == 0:
                page.goto(base + "?verif#/", wait_until="domcontentloaded")
                wait_home(page)
                wait_map(page)
                t0 = time.time()
                phase["probe"] = True
                res = page.evaluate(POSITION_PROBE, {"maxMs": 420_000})
                phase["probe"] = False
                if res.get("error"):
                    check("Position des spots", False, res["error"])
                else:
                    report["positions"] = res["out"]
                    verdicts = [v for v in (judge_position(r) for r in res["out"]) if v]
                    report["position_alerts"] = [msg for _, msg in verdicts]
                    done = len(res["out"])
                    gross = [msg for level, msg in verdicts if level == "error"]
                    detail = f"{done}/{res['total']} spots contrôlés en {time.time() - t0:.0f} s, {len(verdicts)} à revoir"
                    check("Position des spots", not gross, detail)
                    if done < res["total"]:
                        report["position_alerts"].insert(0, f"Contrôle partiel : {done} spots sur {res['total']} (temps limité).")

            # Mentions légales et confidentialité.
            page.goto(base + "mentions-legales.html", wait_until="domcontentloaded")
            page.wait_for_timeout(400)
            title = page.inner_text("h1")
            check("Mentions légales", "Mentions légales" in title and page.query_selector("#hebergeur") is not None, title)
            shot(page, "09-mentions-legales", full_page=True)

            # Ni cookie, ni service extérieur absent de la page de confidentialité.
            cookies = ctx.cookies()
            check("Aucun cookie", not cookies, ", ".join(f"{c['name']} ({c['domain']})" for c in cookies) or "aucun cookie déposé")
            ctx.close()

            # ── Mobile ──
            m = browser.new_context(
                viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True,
                locale="fr-FR", timezone_id="Europe/Paris",
            )
            if prepare:
                prepare(m)
            mp = m.new_page()
            watch(mp)
            mp.goto(base, wait_until="domcontentloaded")
            wait_home(mp)
            wait_map(mp)
            shot(mp, "06-mobile-accueil")
            mp.locator("#map").scroll_into_view_if_needed()
            mp.wait_for_timeout(1200)
            shot(mp, "07-mobile-carte")
            overflow = mp.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
            check("Mobile sans défilement horizontal", overflow <= 0, f"{overflow} px de trop")
            mp.goto(base + "#/spot/la-torche", wait_until="domcontentloaded")
            mp.wait_for_selector(".spot-page h1", timeout=60_000)
            mp.wait_for_timeout(800)
            shot(mp, "08-mobile-fiche", full_page=True)
            m.close()
            browser.close()

    except OpenMeteoDown as e:
        incomplete = str(e)
    except SiteBroken:
        pass

    external = sorted(h for h in hosts if h and h not in ("127.0.0.1", "localhost"))
    report["hosts"] = external
    unknown = [h for h in external if not h.endswith(EXPECTED_HOSTS)]
    check("Services extérieurs", not unknown, f"inattendu : {', '.join(unknown)}" if unknown else ", ".join(external) or "aucun")

    errors = [c for c in report["console"] if not c.startswith("warning")]
    if errors:
        report["problems"].append(f"{len(errors)} erreur(s) dans la console")

    lines = [f"{'OK ' if c['ok'] else 'KO '} {k} : {c['detail']}" for k, c in report["checks"].items()]
    annotate("notice", "Navigateur", "\n".join(lines))
    if incomplete:
        report["incomplete"] = incomplete
        annotate("warning", "Vérification incomplète", f"Open-Meteo injoignable ou quota atteint depuis GitHub, la suite n'a pas pu être testée : {incomplete}")
    if report["console"]:
        annotate("warning", "Console", "\n".join(report["console"][:25]))
    if report["network"]:
        annotate("warning", "Open-Meteo injoignable ou quota atteint par moments (depuis GitHub)", "\n".join(report["network"][:10]))
    if report["failed"]:
        annotate("warning", "Requêtes en échec", "\n".join(report["failed"][:25]))
    if report["probe_console"]:
        uniq = sorted(set(report["probe_console"]))
        annotate("notice", "Fond de carte pendant le contrôle des positions", "\n".join(uniq[:10]))
    if report.get("position_alerts"):
        annotate("warning", "Spots à replacer au bord de l'eau", "\n".join(report["position_alerts"][:60]))
    for prob in report["problems"]:
        annotate("error", "Problème", prob)
    with open(os.path.join(out, "navigateur.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    return 1 if report["problems"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "captures"))

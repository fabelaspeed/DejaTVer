#!/usr/bin/env python3
"""dejaTVer — backend v2 ("de donde sea, así sea de donde sea").
Buscador multi-fuente con yt-dlp + ffmpeg. Front súper básico servido desde ../frontend/.
Sin frameworks externos: solo librería estándar de Python + yt-dlp en CLI.

Cómo busca (/search):
  1. YouTube con yt-dlp ytsearch en modo plano (--flat-playlist): rápido (~4 s)
     y con duración real en esta versión de yt-dlp. Resultados en caché 10 min.
  2. Si YouTube da pocos (<3) o ningún resultado, respaldo web: DuckDuckGo Lite
     (lite.duckduckgo.com, sin API key) para encontrar enlaces públicos de donde sea,
     y cada enlace se comprueba con yt-dlp (1754 extractores: YouTube, Vimeo,
     Dailymotion, Archive.org, Pornhub, RedTube y más, contenido adulto 18+ incluido).
     Solo se muestra lo que realmente se encontró y de dónde salió; nada inventado.

Cómo descarga (/download):
  Prueba en orden las fuentes encontradas para ese título hasta que una funcione.
  Si una falla, clasifica el motivo (DRM, login, pago, privado, no disponible,
  geo-bloqueo) y lo dice claro en el JSON, y pasa a la siguiente. Nunca se queda callado.

Endpoints:
  GET /health
  GET /search?q=...&type=musica|video|serie|pelicula|todo
  GET /download?id=<youtube_id_o_url>&format=mp3|mp4|mkv&subs=es
  GET /subtitles?id=<youtube_id_o_url>&lang=es
  GET /download-season?series=El+Internado+Laguna+Negra&season=1&format=mp4|mkv&subs=es
"""
import html as html_lib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
BACKEND = Path(__file__).resolve().parent
DOWNLOADS = Path(os.environ.get("DEJATVER_DOWNLOADS", BASE / "downloads"))
FRONTEND = BASE / "frontend"
DOWNLOADS.mkdir(parents=True, exist_ok=True)

PORT = int(os.environ.get("PORT", os.environ.get("DEJATVER_PORT", "8765")))
HOST = os.environ.get("DEJATVER_HOST", "0.0.0.0")
VERSION = "v2.9-cobalt"

# Cobalt: segunda vía de descarga cuando yt-dlp no puede con YouTube
# desde la IP del servidor. API pública y gratis, sin cuenta ni llave.
# La oficial (api.cobalt.tools) bloquea peticiones de servidor con
# Cloudflare 403, así que se usan instancias de la comunidad que
# aceptan POST directo (ver cobalt.directory). Verificado 10-dic-2026:
# rue-cobalt.xenon.zone y cobaltapi.cjs.nz responden; otras piden
# JWT (squair, qwkuns, rpkiinval, lamps-dev) o se caen. OJO: Cobalt
# tampoco pudo con Los Dos Carnales (error.api.youtube.login en las
# dos instancias, audio y video), pero sí descargó otros videos
# (Rick Astley MP3 real, 8.5 MB, 213 s). Es un respaldo parcial.
COBALT_APIS = ["https://rue-cobalt.xenon.zone/",
               "https://cobaltapi.cjs.nz/"]
COBALT_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
             "AppleWebKit/537.36 (KHTML, like Gecko) "
             "Chrome/131.0.0.0 Safari/537.36")

# Clientes de YouTube en orden: las IP de servidores (Render, etc.) reciben
# "Sign in to confirm you're not a bot" con el cliente web; yt-dlp prueba
# cada cliente hasta que uno devuelva el video. Sin cuentas ni cookies.
# (player_skip=webpage,configs NO se usa: rompe yt-dlp 2026.12.06 con
# "cannot access local variable 'new_player_ytcfg'".)
YT_ARGS = ["--extractor-args",
           "youtube:player_client=android,ios,web,tv_embedded,mediaconnect"]

# Cookies de la propia cuenta de YouTube (opcional): si existe el archivo,
# yt-dlp lo usa y YouTube ve la sesión del usuario en vez de la IP del
# servidor. El archivo NUNCA se sube a GitHub; en Render vive como
# Secret File en /etc/secrets/cookies.txt. Sin archivo, todo sigue igual.
COOKIES_FILE = Path(os.environ.get("DEJATVER_COOKIES", "/etc/secrets/cookies.txt"))
COOKIE_ARGS = ["--cookies", str(COOKIES_FILE)] if COOKIES_FILE.exists() else []

# Catálogo verificado (no inventado): El Internado Laguna Negra
# 7 temporadas, 71 capítulos. Fuente: fichas de Prime Video / Netflix / Atresplayer.
SERIES_CATALOG = {
    "el internado laguna negra": {
        "title": "El Internado Laguna Negra",
        "seasons": [
            {"season": 1, "episodes": 6},
            {"season": 2, "episodes": 8},
            {"season": 3, "episodes": 9},
            {"season": 4, "episodes": 11},
            {"season": 5, "episodes": 9},
            {"season": 6, "episodes": 13},
            {"season": 7, "episodes": 15},
        ],
        "total_episodes": 71,
        "platforms": ["Prime Video", "Netflix", "Atresplayer"],
        "note": "En Prime/Netflix/Atresplayer el contenido tiene DRM y NO se puede descargar con yt-dlp. Lo que sí descarga dejaTVer son los capítulos completos subidos a YouTube (cuando existen) y otras fuentes abiertas que yt-dlp soporte.",
    }
}

YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

# Dominios que nunca son video descargable (letras, fichas, streaming con DRM, tiendas).
SKIP_DOMAINS = (
    "letras.com", "genius.com", "azlyrics.com", "cancioneros.com",
    "wikipedia.org", "spotify.com", "deezer.com", "shazam.com",
    "imdb.com", "justwatch.com", "filmaffinity.com", "sensacine.com",
    "google.com", "facebook.com", "instagram.com", "twitter.com", "x.com",
    "amazon.", "netflix.com", "atresplayer.com", "movistarplus.es",
    "hbo.com", "max.com", "disneyplus.com", "paramountplus.com",
)

# Caché en memoria de búsquedas (10 min): la búsqueda plana ya es rápida,
# pero repetir la misma consulta no vuelve a pegarle a YouTube.
_CACHE = {}
_CACHE_TTL = 600


def fmt_duration(seconds):
    if seconds is None:
        return None
    try:
        s = int(seconds)
    except (TypeError, ValueError):
        return None
    h, m = divmod(s, 3600)
    m, sec = divmod(m, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


TRAILER_RE = re.compile(r"\b(trailer|tráiler|teaser|avance|preview|sneak\s*peek)\b", re.I)


def is_trailer(title):
    """True si el título es un tráiler/avance/teaser. Regla de christian
    (10-dic-2026): no queremos descargar trailers, solo películas
    completas o capítulos completos."""
    return bool(title) and bool(TRAILER_RE.search(title))


def yt_search(query, limit=10):
    """Busca en YouTube con yt-dlp ytsearch en modo plano. Rápido (~4 s) y
    con duración real en yt-dlp 2026.12.06. Devuelve (lista, error_o_None)."""
    key = ("yt", query, limit)
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < _CACHE_TTL:
        return list(hit[1]), None
    cmd = [sys.executable, "-m", "yt_dlp", *YT_ARGS, f"ytsearch{limit}:{query}",
           "-J", "--flat-playlist", "--no-warnings", "--no-playlist"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return [], "yt-dlp tardó más de 60 s en buscar en YouTube"
    if r.returncode != 0 or not r.stdout.strip():
        return [], (r.stderr.strip().splitlines() or ["yt-dlp sin resultados"])[-1][:300]
    try:
        data = json.loads(r.stdout)
    except json.JSONDecodeError:
        return [], "respuesta de yt-dlp no era JSON"
    out = []
    want_trailer = bool(TRAILER_RE.search(query))
    for e in (data.get("entries") or []):
        if not e or not e.get("id"):
            continue
        if not want_trailer and is_trailer(e.get("title")):
            continue
        thumbs = e.get("thumbnails") or []
        thumb = thumbs[-1].get("url") if thumbs else None
        dur = e.get("duration")
        out.append({
            "id": e.get("id"),
            "title": e.get("title"),
            "uploader": e.get("uploader") or e.get("channel"),
            "duration": dur,
            "duration_string": e.get("duration_string") or fmt_duration(dur),
            "url": f"https://www.youtube.com/watch?v={e.get('id')}",
            "thumbnail": thumb,
            "source": "YouTube",
        })
    _CACHE[key] = (time.time(), out)
    return out, None


def yt_probe(url):
    """Comprueba si yt-dlp puede leer una URL (sin descargar). Devuelve
    dict con título/duración/uploader, o (None, motivo)."""
    cmd = [sys.executable, "-m", "yt_dlp", *YT_ARGS, *COOKIE_ARGS, "-J", "--no-download",
           "--no-playlist", "--no-warnings", url]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=12)
    except subprocess.TimeoutExpired:
        return None, "tardó más de 12 s en responder"
    if r.returncode != 0 or not r.stdout.strip():
        tail = (r.stderr.strip().splitlines() or ["no se pudo leer el enlace"])[-1][:300]
        return None, tail
    try:
        e = json.loads(r.stdout)
    except json.JSONDecodeError:
        return None, "respuesta de yt-dlp no era JSON"
    dur = e.get("duration")
    thumbs = e.get("thumbnails") or []
    return {
        "id": e.get("id") or url,
        "title": e.get("title") or url,
        "uploader": e.get("uploader") or e.get("channel"),
        "duration": dur,
        "duration_string": e.get("duration_string") or fmt_duration(dur),
        "url": e.get("webpage_url") or url,
        "thumbnail": thumbs[-1].get("url") if thumbs else None,
        "source": domain_name(url),
    }, None


def domain_name(url):
    try:
        host = urllib.parse.urlparse(url).netloc.lower()
    except Exception:
        return "Web"
    host = host[4:] if host.startswith("www.") else host
    labels = {"youtube.com": "YouTube", "youtu.be": "YouTube",
              "vimeo.com": "Vimeo", "dailymotion.com": "Dailymotion",
              "archive.org": "Archive.org", "pornhub.com": "Pornhub",
              "redtube.com": "RedTube", "xvideos.com": "XVideos",
              "xhamster.com": "xHamster", "soundcloud.com": "SoundCloud"}
    return labels.get(host, host)


def web_search_lite(query, limit=10):
    """Búsqueda web ligera con DuckDuckGo Lite (sin API key). Devuelve
    [{'url':..., 'title':...}] de enlaces reales encontrados en la web."""
    url = "https://lite.duckduckgo.com/lite/?q=" + urllib.parse.quote_plus(query)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            page = resp.read().decode("utf-8", "ignore")
    except Exception as e:
        return [], f"la búsqueda web falló: {e}"
    out, seen = [], set()
    # Los enlaces vienen como //duckduckgo.com/l/?uddg=<url>&rut=... con el título
    # en el texto del enlace: class='result-link'>Título</a>
    pat = re.compile(r"href=\"[^\"]*uddg=([^\"&]+)[^\"]*\"[^>]*class='result-link'>(.*?)</a>", re.S)
    for m in pat.finditer(page):
        try:
            target = urllib.parse.unquote(m.group(1))
        except Exception:
            continue
        title = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        title = html_lib.unescape(title)
        if not target.startswith("http") or target in seen:
            continue
        host = urllib.parse.urlparse(target).netloc.lower()
        if any(d in host for d in SKIP_DOMAINS):
            continue
        seen.add(target)
        out.append({"url": target, "title": title or target})
        if len(out) >= limit:
            break
    return out, None


def clubhd_search(query, want=3):
    """Club-HD como fuente: foro XenForo, entra sin login (seguridad mínima).
    Su buscador POST da 400 a invitados, así que se lee la página de búsqueda
    GET y la portada, se filtran los hilos por las palabras del título, y
    siempre se añade el enlace directo a buscar ahí. Son enlaces externos:
    el MKV 1080p/4K Latino se descarga desde Club-HD (filehosts, contraseña
    www.club-hd.com), no con yt-dlp. Devuelve [{'id':url,'title':...}]."""
    words = [w for w in re.split(r"[^A-Za-z0-9áéíóúñ]+", query.lower()) if len(w) > 2]
    out, seen = [], set()

    def fetch(url):
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.read().decode("utf-8", "ignore")
        except Exception:
            return ""

    pages = [
        "https://club-hd.com/search/?keywords=" + urllib.parse.quote_plus(query),
        "https://club-hd.com/",
    ]
    for page_url in pages:
        page = fetch(page_url)
        if not page:
            continue
        for m in re.finditer(r'href="(https://club-hd\.com/threads/[^"]+)"[^>]*>(.*?)</a>', page, re.S):
            url, title = m.group(1), re.sub(r"<[^>]+>", "", m.group(2)).strip()
            title = html_lib.unescape(title)
            if not title or url in seen or len(title) < 4:
                continue
            low = title.lower()
            if "membres" in low or "vip" in low and "1080p" not in low and "4k" not in low:
                continue
            if words and not any(w in low for w in words):
                continue
            seen.add(url)
            out.append({
                "id": url, "title": title, "uploader": "Club-HD",
                "duration": None, "duration_string": None,
                "url": url, "thumbnail": None, "source": "Club-HD",
                "external": True,
                "note": "MKV 1080p/4K Latino en Club-HD — descarga desde ahí (filehosts, contraseña www.club-hd.com).",
            })
            if len(out) >= want:
                return out
    # Siempre el enlace directo a buscar ahí, aunque no haya coincidencias.
    search_url = "https://club-hd.com/search/?keywords=" + urllib.parse.quote_plus(query)
    if search_url not in seen:
        out.append({
            "id": search_url, "title": f"Buscar '{query}' en Club-HD",
            "uploader": "Club-HD", "duration": None, "duration_string": None,
            "url": search_url, "thumbnail": None, "source": "Club-HD",
            "external": True,
            "note": "Catálogo MKV 1080p/4K Latino — abre Club-HD y descarga desde ahí.",
        })
    return out


def web_candidates(query, want=4):
    """Respaldo web: busca enlaces en la web y comprueba con yt-dlp cuáles
    se pueden descargar de verdad. Solo devuelve los comprobados."""
    links, err = web_search_lite(query, limit=8)
    if err or not links:
        return [], err
    probed = []

    def check(link):
        info, perr = yt_probe(link["url"])
        if info:
            if not info.get("title") or info["title"] == link["url"]:
                info["title"] = link["title"]
            return info
        return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        for info in pool.map(check, links):
            if info and len(probed) < want:
                probed.append(info)
    return probed, None


def classify_download_error(text):
    """Clasifica el motivo por el que falló una descarga, en español claro."""
    t = (text or "").lower()
    if "drm" in t or "widevine" in t or "encrypted" in t or "cifrado" in t:
        return "drm", "Tiene DRM (protección anticopia, como Netflix o Prime): no se puede descargar con yt-dlp."
    if "login" in t or "sign in" in t or "log in" in t or "cookies" in t or "confirm your age" in t or "age" in t and "verify" in t:
        return "login", "Pide iniciar sesión o verificar edad/cuenta: contenido privado o con acceso restringido."
    if "premium" in t or "subscribe" in t or "purchase" in t or "paywall" in t or "payment" in t:
        return "pago", "Es de pago o suscripción: hay que pagar o estar suscrito para verlo."
    if "private" in t or "privado" in t:
        return "privado", "El video es privado."
    if "geo" in t or "blocked in your country" in t or "not available in your country" in t:
        return "geo", "Bloqueado por región (geo-bloqueo)."
    if "unavailable" in t or "removed" in t or "deleted" in t or "not available" in t or "404" in t:
        return "no_disponible", "El video ya no está disponible o lo borraron."
    if "copyright" in t:
        return "copyright", "Bloqueado por derechos de autor en esa fuente."
    return "otro", (text or "error desconocido")[:300]


def find_series(query):
    q = query.lower()
    for key, info in SERIES_CATALOG.items():
        if key in q or ("internado" in q and "laguna" in q):
            return info
    return None


def info_for_url(url):
    """Info de un enlace pegado (estilo SaveFrom): título, canal, duración
    y miniatura, sin descargar nada. Devuelve dict o None."""
    cmd = [sys.executable, "-m", "yt_dlp", *YT_ARGS, *COOKIE_ARGS, "-j", "--no-playlist",
           "--no-warnings", url]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    try:
        d = json.loads(r.stdout.strip().splitlines()[0])
    except Exception:
        return None
    dur = d.get("duration")
    return {
        "id": url, "title": d.get("title") or url,
        "uploader": d.get("uploader") or d.get("channel") or domain_name(url),
        "duration": dur,
        "duration_string": fmt_duration(dur),
        "url": url, "thumbnail": d.get("thumbnail"),
        "source": domain_name(url),
        "download_formats": ["mp4", "mkv", "mp3"],
        "download_url_mp4": "/download?id=" + urllib.parse.quote_plus(url) + "&format=mp4",
        "download_url_mkv": "/download?id=" + urllib.parse.quote_plus(url) + "&format=mkv",
        "download_url_mp4_subs_es": "/download?id=" + urllib.parse.quote_plus(url) + "&format=mp4&subs=es",
        "download_url": "/download?id=" + urllib.parse.quote_plus(url) + "&format=mp3",
        "subtitles_url": "/subtitles?id=" + urllib.parse.quote_plus(url) + "&lang=es",
        "quality": "best",
    }


def search_handler(q, type_):
    t0 = time.time()
    type_ = (type_ or "todo").lower()
    series = find_series(q) if type_ in ("todo", "serie") else None

    if series:
        yt_query = "El Internado Laguna Negra capitulo completo"
        limit = 10
    else:
        yt_query = q
        limit = 10 if type_ == "musica" else 8

    results, err = yt_search(yt_query, limit=limit)
    sources = ["YouTube"]
    web_fallback = False
    web_note = None

    # Respaldo web si YouTube dio pocos o ningún resultado: de donde sea.
    if len(results) < 3:
        web_queries = [q]
        if type_ == "serie":
            web_queries.append(q + " capitulo completo")
        elif type_ == "pelicula":
            web_queries.append(q + " pelicula completa")
        elif type_ in ("video", "todo"):
            web_queries.append(q + " video")
        seen_urls = {r["url"] for r in results}
        for wq in web_queries:
            # Segunda consulta web solo si la primera no aportó nada y aún hay tiempo.
            if web_fallback and len(results) >= 6:
                break
            if time.time() - t0 > 35:
                break
            extra, werr = web_candidates(wq, want=4)
            new = [r for r in extra if r["url"] not in seen_urls
                   and not (not TRAILER_RE.search(q) and is_trailer(r.get("title")))]
            if new:
                web_fallback = True
                if "Web (DuckDuckGo Lite)" not in sources:
                    sources.append("Web (DuckDuckGo Lite)")
                for r in new:
                    seen_urls.add(r["url"])
                    results.append(r)
            if len(results) >= 6:
                break
        if web_fallback:
            web_note = "YouTube dio pocos resultados, así que se buscó también en la web y se comprobaron los enlaces con yt-dlp."
        elif err:
            web_note = f"Respaldo web sin resultados nuevos ({werr or 'sin enlaces comprobables'})."

    for r in results:
        if type_ == "musica":
            r["download_format"] = "mp3"
            r["download_formats"] = ["mp3"]
            r["download_url"] = "/download?id=" + urllib.parse.quote(r["id"], safe="") + "&format=mp3"
        else:
            r["download_format"] = "mp4"
            r["download_formats"] = ["mp4", "mkv"]
            r["download_url"] = "/download?id=" + urllib.parse.quote(r["id"], safe="") + "&format=mp4"
            r["download_url_mp4"] = r["download_url"]
            r["download_url_mkv"] = "/download?id=" + urllib.parse.quote(r["id"], safe="") + "&format=mkv"
            r["download_url_mp4_subs_es"] = r["download_url"] + "&subs=es"
            r["download_url_mkv_subs_es"] = r["download_url_mkv"] + "&subs=es"
        # Subtítulos: archivo .srt aparte, o incrustados con &subs=es en /download
        r["subtitles_url"] = "/subtitles?id=" + urllib.parse.quote(r["id"], safe="") + "&lang=es"
        r["subtitles_url_en"] = "/subtitles?id=" + urllib.parse.quote(r["id"], safe="") + "&lang=en"

    resp = {"query": q, "type": type_, "results": results, "count": len(results),
            "sources": sources, "web_fallback": web_fallback,
            "quality": "best",
            "search_ms": int((time.time() - t0) * 1000)}
    # Club-HD como fuente (películas/series/video, no música): MKV 1080p/4K Latino.
    if type_ != "musica" and time.time() - t0 < 25:
        try:
            club = clubhd_search(q, want=3)
        except Exception:
            club = []
        seen_urls = {r["url"] for r in results}
        new_club = [r for r in club if r["url"] not in seen_urls]
        if new_club:
            if "Club-HD" not in sources:
                sources.append("Club-HD")
            for r in new_club:
                r["download_format"] = "mkv"
                r["download_formats"] = ["mkv"]
                r["download_url"] = r["url"]
                r["download_url_mkv"] = r["url"]
                results.append(r)
            resp["results"] = results
            resp["count"] = len(results)
            resp["sources"] = sources
    if err and not results:
        resp["warning"] = err
    if web_note:
        resp["web_note"] = web_note
    if series:
        seasons = []
        for s in series["seasons"]:
            eps = [{
                "season": s["season"],
                "episode": n,
                "label": f"{s['season']}x{n:02d}",
                "search_query": f"El Internado Laguna Negra {s['season']}x{n:02d} capitulo completo",
            } for n in range(1, s["episodes"] + 1)]
            seasons.append({
                "season": s["season"],
                "episodes": s["episodes"],
                "episode_list": eps,
                "download_season_url": f"/download-season?series={urllib.parse.quote(series['title'])}&season={s['season']}&format=mp4",
                "download_season_url_mp4": f"/download-season?series={urllib.parse.quote(series['title'])}&season={s['season']}&format=mp4",
                "download_season_url_mkv": f"/download-season?series={urllib.parse.quote(series['title'])}&season={s['season']}&format=mkv",
                "download_season_url_mp4_subs_es": f"/download-season?series={urllib.parse.quote(series['title'])}&season={s['season']}&format=mp4&subs=es",
            })
        resp["series"] = {
            "title": series["title"],
            "total_episodes": series["total_episodes"],
            "total_seasons": len(series["seasons"]),
            "platforms": series["platforms"],
            "note": series["note"],
            "seasons": seasons,
        }
    return resp


def safe_filename(name):
    name = re.sub(r'[\\/:*?"<>|]', "", name).strip()
    return name[:120] or "descarga"


def download_video_one(url, fmt, subs=None):
    """Una sola descarga con yt-dlp + ffmpeg. Devuelve (Path, None) o (None, error).
    fmt: mp3 | mp4 | mkv. subs: None, o idioma(s) como 'es', 'en' o 'es,en':
    descarga e incrusta los subtítulos en el video (mp4/mkv)."""
    if fmt == "mp3":
        cmd = [sys.executable, "-m", "yt_dlp", *YT_ARGS, *COOKIE_ARGS, "-x", "--audio-format", "mp3",
               "--audio-quality", "0", "-o", str(DOWNLOADS / "%(title)s.%(ext)s"),
               "--no-warnings", url]
        ext = ".mp3"
    elif fmt == "mkv":
        cmd = [sys.executable, "-m", "yt_dlp", *YT_ARGS, *COOKIE_ARGS,
               "-f", "bv*+ba/b",
               "--format-sort", "res,fps,codec",
               "--merge-output-format", "mkv",
               "-o", str(DOWNLOADS / "%(title)s.%(ext)s"),
               "--no-warnings", url]
        ext = ".mkv"
    else:
        # MP4 siempre en la mejor calidad: mejor video + mejor audio, sin
        # limitar a ext=mp4 (eso capaba la resolución). ffmpeg lo mete en MP4.
        cmd = [sys.executable, "-m", "yt_dlp", *YT_ARGS, *COOKIE_ARGS,
               "-f", "bv*+ba/b",
               "--format-sort", "res,fps,codec",
               "--merge-output-format", "mp4",
               "--remux-video", "mp4",
               "-o", str(DOWNLOADS / "%(title)s.%(ext)s"),
               "--no-warnings", url]
        ext = ".mp4"
    if subs and fmt in ("mp4", "mkv"):
        subs = re.sub(r"[^a-zA-Z,]", "", subs) or "es"
        cmd = cmd[:-1] + ["--write-subs", "--write-auto-subs",
                          "--sub-langs", subs, "--sub-format", "srt/best",
                          "--embed-subs", url]
    before = {p.name for p in DOWNLOADS.iterdir()}
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        return None, "la descarga tardó más de 10 minutos"
    if r.returncode != 0:
        tail = (r.stderr.strip().splitlines() or ["error desconocido"])[-3:]
        return None, " ".join(tail)[:500]
    after = [p for p in DOWNLOADS.iterdir() if p.name not in before and p.suffix.lower() == ext]
    if not after:
        cands = sorted(DOWNLOADS.glob(f"*{ext}"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not cands:
            return None, "yt-dlp terminó bien pero no apareció el archivo"
        after = [cands[0]]
    return max(after, key=lambda p: p.stat().st_mtime), None


def cobalt_download(url, fmt):
    """Descarga con la API de Cobalt (respaldo cuando yt-dlp falla).
    fmt: mp3 | mp4 | mkv (mkv se saca remuxeando el mp4 con ffmpeg).
    Devuelve (Path, None) o (None, error). Sin subtítulos por esta vía."""
    if fmt == "mp3":
        body = {"url": url, "downloadMode": "audio", "audioFormat": "mp3",
                "audioBitrate": "320", "filenameStyle": "basic"}
        want_ext = ".mp3"
    else:
        body = {"url": url, "downloadMode": "auto", "videoQuality": "max",
                "filenameStyle": "basic"}
        want_ext = ".mp4"
    headers = {"Accept": "application/json", "Content-Type": "application/json",
               "User-Agent": COBALT_UA, "Accept-Language": "es-MX,es;q=0.9",
               "Origin": "https://cobalt.tools", "Referer": "https://cobalt.tools/"}
    last_err = "Cobalt no respondió"
    # Las instancias de la comunidad son inestables: se reintenta 2 veces
    # por API (nuevo túnel cada vez) antes de pasar a la siguiente.
    for api in COBALT_APIS:
        for _try in range(2):
            try:
                req = urllib.request.Request(api, data=json.dumps(body).encode(),
                                             headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=60) as r:
                    data = json.loads(r.read())
            except urllib.error.HTTPError as e:
                try:
                    data = json.loads(e.read().decode() or "{}")
                except Exception:
                    data = {}
                last_err = (data.get("error") or {}).get("code") or f"HTTP {e.code}"
                break
            except Exception as e:
                last_err = str(e)[:200]
                continue
            status = data.get("status")
            file_url = data.get("url")
            if status == "picker" and data.get("picker"):
                file_url = (data["picker"][0] or {}).get("url")
                status = "tunnel" if file_url else status
            if status not in ("tunnel", "stream", "redirect") or not file_url:
                last_err = (data.get("error") or {}).get("code") or f"sin enlace ({status})"
                break
            fname = safe_filename(data.get("filename") or "descarga") or "descarga"
            if not fname.lower().endswith(want_ext):
                fname += want_ext
            dest = DOWNLOADS / fname
            try:
                freq = urllib.request.Request(file_url, headers={"User-Agent": COBALT_UA})
                with urllib.request.urlopen(freq, timeout=600) as r:
                    with open(dest, "wb") as f:
                        while True:
                            chunk = r.read(1 << 20)
                            if not chunk:
                                break
                            f.write(chunk)
            except Exception as e:
                last_err = f"no se pudo bajar el archivo de Cobalt: {e}"[:200]
                dest.unlink(missing_ok=True)
                continue
            if dest.stat().st_size < 10_000:
                dest.unlink(missing_ok=True)
                last_err = "Cobalt devolvió un archivo vacío"
                continue
            if fmt == "mkv":
                mkv = dest.with_suffix(".mkv")
                r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(dest),
                                    "-c", "copy", str(mkv)],
                                   capture_output=True, text=True, timeout=600)
                dest.unlink(missing_ok=True)
                if r.returncode != 0 or not mkv.exists():
                    return None, "Cobalt bajó el video pero no se pudo pasar a MKV"
                return mkv, None
            return dest, None
    return None, last_err


def resolve_candidates(vid_or_url, title_hint=None):
    """Convierte un id, una URL o un título en una lista de URLs a probar, en orden."""
    if YOUTUBE_ID_RE.match(vid_or_url):
        return [f"https://www.youtube.com/watch?v={vid_or_url}"]
    if vid_or_url.startswith("http"):
        return [vid_or_url]
    # Título o texto libre: busca en YouTube los 3 primeros y pruébalos en orden.
    query = title_hint or vid_or_url
    results, _ = yt_search(query, limit=3)
    urls = [r["url"] for r in results if r.get("url")]
    if not urls:
        extra, _ = web_candidates(query, want=3)
        urls = [r["url"] for r in extra if r.get("url")]
    return urls


def download_subtitles_one(url, lang="es"):
    """Baja solo los subtítulos (.srt) de un video. Devuelve (Path, None) o (None, error)."""
    lang = re.sub(r"[^a-zA-Z,]", "", lang) or "es"
    cmd = [sys.executable, "-m", "yt_dlp", *YT_ARGS, *COOKIE_ARGS,
           "--write-subs", "--write-auto-subs", "--sub-langs", lang,
           "--sub-format", "srt/best", "--skip-download",
           "-o", str(DOWNLOADS / "%(title)s.%(ext)s"),
           "--no-warnings", url]
    before = {p.name for p in DOWNLOADS.iterdir()}
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        return None, "la descarga de subtítulos tardó más de 5 minutos"
    if r.returncode != 0:
        tail = (r.stderr.strip().splitlines() or ["error desconocido"])[-3:]
        return None, " ".join(tail)[:500]
    after = [p for p in DOWNLOADS.iterdir() if p.name not in before and p.suffix.lower() == ".srt"]
    if not after:
        cands = sorted(DOWNLOADS.glob("*.srt"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not cands:
            return None, "ese video no tiene subtítulos en ese idioma (ni automáticos)"
        after = [cands[0]]
    return max(after, key=lambda p: p.stat().st_mtime), None


def download_video(vid_or_url, fmt, title_hint=None, subs=None):
    """Prueba las fuentes en orden hasta que una funcione.
    El bloqueo de YouTube ("inicia sesión") es intermitente: a veces pasa
    al reintentar, así que cada fuente se reintenta hasta 3 veces con
    5 s de pausa cuando el fallo es de ese tipo.
    Devuelve (Path, None, intentos) o (None, error, intentos)."""
    candidates = resolve_candidates(vid_or_url, title_hint)
    if not candidates:
        return None, "no se encontró ninguna fuente para descargar eso", []
    attempts = []
    for url in candidates:
        fpath, err = download_video_one(url, fmt, subs=subs)
        if fpath:
            attempts.append({"source": domain_name(url), "url": url, "ok": True,
                             "file": fpath.name})
            return fpath, None, attempts
        reason, msg = classify_download_error(err)
        # Reintento solo para el bloqueo intermitente de YouTube.
        tries = 1
        while reason == "login" and tries < 3:
            time.sleep(5)
            tries += 1
            fpath, err = download_video_one(url, fmt, subs=subs)
            if fpath:
                attempts.append({"source": domain_name(url), "url": url, "ok": True,
                                 "file": fpath.name})
                return fpath, None, attempts
            reason, msg = classify_download_error(err)
        # Respaldo Cobalt (otra vía, otros servidores) antes de rendirse.
        cpath, cerr = cobalt_download(url, fmt)
        if cpath:
            attempts.append({"source": "Cobalt", "url": url, "ok": True,
                             "file": cpath.name})
            return cpath, None, attempts
        attempts.append({"source": domain_name(url), "url": url, "ok": False,
                         "reason": reason, "error": msg})
        attempts.append({"source": "Cobalt", "url": url, "ok": False,
                         "reason": "cobalt", "error": cerr})
    return None, attempts[-1]["error"] if attempts else "sin fuentes", attempts


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        sys.stderr.write("[dejaTVer] %s\n" % a[0] % a[1:])

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        path = parsed.path

        if path in ("/", "/index.html"):
            f = FRONTEND / "index.html"
            if f.exists():
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(f.read_bytes())
            else:
                self.send_text(404, "front no encontrado")
            return

        if path == "/health":
            self.send_json({"ok": True, "version": VERSION, "downloads_dir": str(DOWNLOADS)})
            return

        # Archivos estáticos del front (logo.png = v6 con colibrí real)
        if path.startswith("/") and ".." not in path:
            f = FRONTEND / path.lstrip("/")
            if f.is_file():
                ctype = {".png": "image/png", ".jpg": "image/jpeg",
                         ".svg": "image/svg+xml", ".ico": "image/x-icon",
                         ".css": "text/css", ".js": "text/javascript"}.get(f.suffix.lower(), "application/octet-stream")
                data = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

        if path == "/info":
            url = (qs.get("url", [""])[0] or "").strip()
            if not url.startswith("http"):
                self.send_json({"error": "falta ?url= con un enlace http(s)"}, 400)
                return
            info = info_for_url(url)
            if not info:
                self.send_json({"error": "no se pudo leer ese enlace (puede tener DRM, login o estar borrado)", "url": url}, 502)
                return
            self.send_json(info)
            return

        if path == "/search":
            q = (qs.get("q", [""])[0] or "").strip()
            type_ = qs.get("type", ["todo"])[0]
            if not q:
                self.send_json({"error": "falta ?q="}, 400)
                return
            try:
                resp = search_handler(q, type_)
            except Exception as e:
                self.send_json({"error": str(e)}, 500)
                return
            self.send_json(resp)
            return

        if path == "/download":
            vid = (qs.get("id", [""])[0] or "").strip()
            title_hint = (qs.get("q", [""])[0] or "").strip() or None
            fmt = (qs.get("format", ["mp3"])[0] or "mp3").lower()
            if fmt not in ("mp3", "mp4", "mkv"):
                fmt = "mp3"
            subs = (qs.get("subs", [""])[0] or "").strip() or None
            if subs in ("1", "true", "si", "sí"):
                subs = "es,en"
            if not vid:
                self.send_json({"error": "falta ?id= (o ?q= con el título)"}, 400)
                return
            fpath, err, attempts = download_video(vid, fmt, title_hint, subs=subs)
            if err:
                self.send_json({"error": err, "id": vid, "attempts": attempts}, 502)
                return
            self.send_file(fpath)
            return

        if path == "/subtitles":
            vid = (qs.get("id", [""])[0] or "").strip()
            lang = (qs.get("lang", ["es"])[0] or "es").strip()
            if not vid:
                self.send_json({"error": "falta ?id="}, 400)
                return
            candidates = resolve_candidates(vid)
            if not candidates:
                self.send_json({"error": "no se encontró ninguna fuente para ese video"}, 404)
                return
            fpath, err = download_subtitles_one(candidates[0], lang=lang)
            if err:
                self.send_json({"error": err, "id": vid, "lang": lang}, 502)
                return
            self.send_file(fpath)
            return

        if path == "/download-season":
            series_name = (qs.get("series", [""])[0] or "").strip()
            try:
                season = int(qs.get("season", ["1"])[0])
            except ValueError:
                self.send_json({"error": "season debe ser número"}, 400)
                return
            fmt = (qs.get("format", ["mp4"])[0] or "mp4").lower()
            if fmt not in ("mp4", "mkv"):
                fmt = "mp4"
            subs = (qs.get("subs", [""])[0] or "").strip() or None
            if subs in ("1", "true", "si", "sí"):
                subs = "es,en"
            series = find_series(series_name)
            if not series:
                self.send_json({"error": "serie no reconocida en el catálogo"}, 404)
                return
            n_eps = next((s["episodes"] for s in series["seasons"] if s["season"] == season), None)
            if n_eps is None:
                self.send_json({"error": "temporada no existe"}, 404)
                return
            downloaded, failed = [], []
            for n in range(1, n_eps + 1):
                label = f"{season}x{n:02d}"
                q = f"El Internado Laguna Negra {label} capitulo completo"
                results, _ = yt_search(q, limit=3)
                fpath, err, attempts = (None, "no se encontró en YouTube", [])
                if results:
                    fpath, err, attempts = download_video(results[0]["id"], fmt, subs=subs)
                if not fpath:
                    # Respaldo web por capítulo: de donde sea.
                    extra, _ = web_candidates(q, want=2)
                    for cand in extra:
                        fpath, err, attempts = download_video(cand["url"], fmt, subs=subs)
                        if fpath:
                            break
                if err:
                    failed.append({"episode": label, "error": err, "attempts": attempts})
                else:
                    downloaded.append({"episode": label,
                                       "title": results[0]["title"] if results else label,
                                       "file": fpath.name,
                                       "size_bytes": fpath.stat().st_size,
                                       "attempts": attempts})
            self.send_json({"series": series["title"], "season": season,
                            "downloaded": downloaded, "failed": failed,
                            "note": "Por temporada se descarga capítulo por capítulo: primero YouTube y, si no hay nada, respaldo web. Los que fallen (DRM, borrados, geo-bloqueo, pago) quedan en 'failed' con su motivo."})
            return

        self.send_text(404, "ruta no encontrada")

    # helpers
    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_text(self, code, msg):
        body = msg.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, fpath):
        data = fpath.read_bytes()
        ctype = {"mp3": "audio/mpeg", ".mp3": "audio/mpeg",
                 ".mp4": "video/mp4", ".mkv": "video/x-matroska",
                 ".srt": "text/plain; charset=utf-8"}.get(fpath.suffix.lower(), "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition",
                         f'attachment; filename="{urllib.parse.quote(fpath.name)}"')
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    print(f"dejaTVer backend {VERSION} en http://{HOST}:{PORT}/  (descargas en {DOWNLOADS})")
    print("Pruebas: /search?q=canciones+de+los+dos+carnales&type=musica")
    print("         /search?q=El+Internado+Laguna+Negra&type=serie")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()

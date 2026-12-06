#!/usr/bin/env python3
"""
Publicador semanal de clips.

Dejas un clip en la carpeta "bandeja" (vídeo + miniatura + título + descripción)
y el programa lo asigna solo al siguiente hueco libre de cada red según
"calendario.csv", prepara el texto como lo pide cada plataforma y lo publica a su hora.

Uso:
    python publicador.py --autorizar-youtube    # una sola vez
    python publicador.py --agenda               # revisa la bandeja y enseña la agenda, sin publicar
    python publicador.py --calendario nuevo.csv # cambia el calendario y replanifica lo pendiente
    python publicador.py --una-vez              # publica lo que toque ahora y termina
    python publicador.py                        # queda en marcha y publica a su hora
    python publicador.py --reintentar           # vuelve a intentar ahora las publicaciones con error
"""

import argparse
import csv
import hashlib
import io
import json
import os
import re
import shutil
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "config.json"
CALENDARIO = BASE / "calendario.csv"
BANDEJA = BASE / "bandeja"
PUBLICADOS = BASE / "publicados"
ESTADO = BASE / "estado.json"
AGENDA = BASE / "agenda.csv"
CLIENT_SECRET = BASE / "client_secret.json"
TOKEN_YT = BASE / "token_youtube.json"
CERROJO = BASE / ".publicador.lock"

EXT_VIDEO = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv"}
EXT_IMAGEN = {".jpg", ".jpeg", ".png"}
REDES = ["youtube", "instagram", "facebook", "threads", "tiktok"]
ALIAS_REDES = {"shorts": "youtube", "youtube shorts": "youtube", "yt": "youtube",
               "reels": "instagram", "instagram reels": "instagram", "ig": "instagram",
               "fb": "facebook", "tik tok": "tiktok"}
DIAS = {"lunes": 0, "martes": 1, "miercoles": 2, "jueves": 3,
        "viernes": 4, "sabado": 5, "domingo": 6}
GRUPOS = {"todos": range(7), "diario": range(7), "laborables": range(5),
          "finde": (5, 6), "fin de semana": (5, 6)}
NOMBRE_DIA = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
LIMITE_TEXTO = {"instagram": 2200, "tiktok": 2200, "threads": 500, "facebook": 5000}
SEGUNDOS_ESTABLE = 60      # un clip se acepta cuando lleva 1 min sin cambiar (copia terminada)
MARGEN_MINUTOS = 2         # no asigna huecos que empiecen en menos de 2 min
CERROJO_CADUCA = 30 * 60   # si otra ejecución lleva 30 min sin dar señales, se considera muerta
REPLANIFICABLES = {"pendiente", "manual"}
FMT = "%Y-%m-%d %H:%M"


# ----------------------------------------------------------------- utilidades

def normalizar(texto):
    texto = unicodedata.normalize("NFD", str(texto).strip().lower())
    return "".join(c for c in texto if unicodedata.category(c) != "Mn")


def leer_texto(ruta):
    datos = Path(ruta).read_bytes()
    try:
        return datos.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        return datos.decode("cp1252", errors="replace").strip()  # Bloc de notas antiguo (ANSI)


def leer_csv(ruta):
    texto = leer_texto(ruta)
    primera = texto.splitlines()[0] if texto else ""
    sep = max([",", ";", "\t"], key=primera.count)  # Excel en español guarda con ";"
    filas = list(csv.DictReader(io.StringIO(texto), delimiter=sep))
    return [{normalizar(k): (v or "").strip() for k, v in f.items() if k} for f in filas]


def guardar_json(ruta, datos):
    tmp = ruta.with_suffix(".tmp")
    tmp.write_text(json.dumps(datos, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, ruta)


def a_fecha(texto, tz):
    return datetime.strptime(texto, FMT).replace(tzinfo=tz)


def recortar(texto, limite):
    return texto if len(texto) <= limite else texto[: limite - 1].rstrip() + "…"


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def cargar_config():
    if not CONFIG.exists():
        sys.exit("No encuentro config.json en la carpeta del programa.")
    try:
        cfg = json.loads(leer_texto(CONFIG))
    except json.JSONDecodeError as e:
        sys.exit(f"config.json tiene un error de formato en la línea {e.lineno}: {e.msg}\n"
                 "Suele ser una coma de más o de menos, o unas comillas sin cerrar.")
    cfg.setdefault("zona_horaria", "Europe/Madrid")
    cfg.setdefault("tolerancia_minutos", 180)
    return cfg


# ----------------------------------------------------------------- calendario

def leer_hora(texto):
    m = re.fullmatch(r"(\d{1,2})(?:[:.h](\d{2}))?h?", texto.replace(" ", "").lower())
    if not m or int(m.group(1)) > 23 or int(m.group(2) or 0) > 59:
        raise ValueError(f"hora '{texto}' no válida (usa HH:MM, por ejemplo 18:30)")
    return int(m.group(1)), int(m.group(2) or 0)


def leer_dias(texto):
    t = normalizar(texto)
    if t in GRUPOS:
        return list(GRUPOS[t])
    if "-" in t:
        a, b = (x.strip() for x in t.split("-", 1))
        if a in DIAS and b in DIAS:
            i, j = DIAS[a], DIAS[b]
            return list(range(i, j + 1)) if i <= j else list(range(i, 7)) + list(range(0, j + 1))
    if t in DIAS:
        return [DIAS[t]]
    raise ValueError(f"día '{texto}' no válido (lunes…domingo, todos, laborables, finde o lunes-viernes)")


def cargar_calendario(ruta=CALENDARIO):
    """Devuelve ({red: [(dia_semana, hora, minuto), ...]}, huella_del_archivo)."""
    if not ruta.exists():
        raise ValueError(f"No encuentro {ruta.name}.")
    filas = leer_csv(ruta)
    if not filas or not {"dia", "hora", "red"} <= set(filas[0]):
        raise ValueError(f"{ruta.name} debe tener las columnas: dia, hora, red")
    cal, errores, zonas = {}, [], set()
    for n, fila in enumerate(filas, start=2):
        if not any(fila.values()):
            continue
        try:
            red = normalizar(fila["red"])
            red = ALIAS_REDES.get(red, red)
            if fila.get("zona"):
                try:
                    ZoneInfo(fila["zona"].strip())
                except Exception:  # noqa: BLE001
                    raise ValueError(f"zona horaria '{fila['zona']}' no válida "
                                     "(ejemplos: Europe/Madrid, America/Argentina/Buenos_Aires)")
                zonas.add(fila["zona"].strip())
            if red not in REDES:
                raise ValueError(f"red '{fila['red']}' no válida ({', '.join(REDES)})")
            h, m = leer_hora(fila["hora"])
            for d in leer_dias(fila["dia"]):
                cal.setdefault(red, set()).add((d, h, m))
        except ValueError as e:
            errores.append(f"  línea {n}: {e}")
    if errores:
        raise ValueError(f"Errores en {ruta.name}:\n" + "\n".join(errores))
    if not cal:
        raise ValueError(f"{ruta.name} no tiene ningún horario.")
    if len(zonas) > 1:
        raise ValueError(f"{ruta.name} mezcla varias zonas horarias ({', '.join(sorted(zonas))}); usa una sola.")
    cal = {red: sorted(huecos) for red, huecos in cal.items()}
    cal["_zona"] = zonas.pop() if zonas else None   # horas escritas en esa zona (si no, la de config)
    huella = hashlib.sha1(json.dumps(cal, sort_keys=True).encode()).hexdigest()
    return cal, huella


def zona_de(cal):
    return ZoneInfo(cal["_zona"]) if cal.get("_zona") else None


def siguiente_hueco(huecos, ocupados, desde, tz, tz_cal=None):
    """Siguiente hueco libre. Los huecos pueden estar escritos en otra zona horaria (tz_cal):
    se convierten a la hora local (tz), cambios de hora incluidos."""
    tz_cal = tz_cal or tz
    limite = desde + timedelta(minutes=MARGEN_MINUTOS)
    inicio = desde.astimezone(tz_cal).date()
    for i in range(0, 400):
        dia = inicio + timedelta(days=i)
        for d, h, m in huecos:
            if d != dia.weekday():
                continue
            fecha = datetime(dia.year, dia.month, dia.day, h, m, tzinfo=tz_cal).astimezone(tz)
            clave = fecha.strftime(FMT)
            if fecha > limite and clave not in ocupados:
                return clave
    return None


# ----------------------------------------------------------------- clips

def buscar_archivo(carpeta, nombres, extensiones):
    archivos = sorted(p for p in carpeta.iterdir()
                      if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in extensiones)
    for p in archivos:
        if normalizar(p.stem).split(".")[0] in nombres:
            return p
    return archivos[0] if archivos else None


def leer_clip(carpeta):
    carpeta = Path(carpeta)
    clip = {
        "carpeta": carpeta,
        "video": buscar_archivo(carpeta, {"video", "clip"}, EXT_VIDEO),
        "miniatura": buscar_archivo(carpeta, {"miniatura", "portada", "thumbnail"}, EXT_IMAGEN),
        "titulo": "", "descripcion": "", "etiquetas": [], "redes": None, "textos": {},
    }
    for p in carpeta.iterdir():
        if not (p.is_file() and p.suffix.lower() == ".txt"):
            continue
        nombre = normalizar(p.stem)
        while nombre.endswith(".txt"):   # titulo.txt.txt (Windows oculta las extensiones)
            nombre = nombre[:-4]
        contenido = leer_texto(p)
        if nombre in ("titulo", "descripcion"):
            clip[nombre] = contenido
        elif nombre == "etiquetas":
            clip["etiquetas"] = [e.strip().lstrip("#") for e in re.split(r"[,\n]", contenido) if e.strip()]
        elif nombre == "redes":
            clip["redes"] = {normalizar(r) for r in re.split(r"[,\n]", contenido) if r.strip()}
        elif "_" in nombre:   # titulo_youtube.txt, descripcion_tiktok.txt...
            campo, red = nombre.rsplit("_", 1)
            if campo in ("titulo", "descripcion") and red in REDES:
                clip["textos"][(campo, red)] = contenido
    return clip


def problemas_clip(clip):
    faltan = []
    if not clip["video"]:
        faltan.append("falta el vídeo")
    if not clip["titulo"]:
        faltan.append("falta titulo.txt (o está vacío)")
    return faltan


def textos_para(clip, red):
    """Prepara título y texto como los quiere cada plataforma."""
    titulo = clip["textos"].get(("titulo", red), clip["titulo"])
    desc = clip["textos"].get(("descripcion", red), clip["descripcion"])
    if red == "youtube":
        limpiar = lambda s: s.replace("<", "").replace(">", "")   # YouTube no admite < >
        d = limpiar(desc).encode("utf-8")[:5000].decode("utf-8", errors="ignore")
        return {"titulo": recortar(limpiar(titulo), 100) or "Sin título", "descripcion": d}
    if red == "facebook":   # Facebook tiene título y descripción separados
        return {"titulo": recortar(titulo, 255), "texto": recortar(desc or titulo, LIMITE_TEXTO[red])}
    if (("descripcion", red) in clip["textos"]) and (("titulo", red) not in clip["textos"]):
        texto = desc   # si hay descripción específica para esa red, se usa tal cual
    else:
        texto = titulo + ("\n\n" + desc if desc else "")
    return {"titulo": titulo, "texto": recortar(texto, LIMITE_TEXTO[red])}


def carpeta_estable(carpeta):
    ultimo = max((p.stat().st_mtime for p in carpeta.rglob("*")), default=carpeta.stat().st_mtime)
    return time.time() - ultimo >= SEGUNDOS_ESTABLE


def escanear_bandeja(estado, ahora, avisar=True):
    BANDEJA.mkdir(exist_ok=True)
    conocidos = {c["id"]: c for c in estado["clips"]}

    # clips cuya carpeta borraste: se cancela lo que quedaba por publicar
    for c in list(estado["clips"]):
        if not (BASE / c["carpeta"]).exists():
            for red in [r for r, p in c["publicaciones"].items() if p["estado"] in REPLANIFICABLES]:
                del c["publicaciones"][red]
            if not c["publicaciones"]:
                estado["clips"].remove(c)
                log(f"Clip '{c['id']}' borrado de la bandeja: cancelado.")

    sueltos = [p.name for p in BANDEJA.iterdir() if p.is_file() and not p.name.startswith(".")
               and p.name.lower() != "desktop.ini"]
    if sueltos and avisar:
        log(f"Hay archivos sueltos en 'bandeja' ({', '.join(sueltos[:5])}). Cada clip tiene que ir "
            "DENTRO de su propia carpeta, p. ej. bandeja/clip_001/video.mp4")

    nuevos = []
    for carpeta in sorted(p for p in BANDEJA.iterdir() if p.is_dir()):
        if carpeta.name in conocidos:
            continue
        clip = leer_clip(carpeta)
        faltan = problemas_clip(clip)
        if faltan:
            if avisar:
                log(f"Bandeja/{carpeta.name}: {', '.join(faltan)}. Lo ignoro hasta que esté completo.")
            continue
        if not carpeta_estable(carpeta):
            if avisar:
                log(f"Bandeja/{carpeta.name}: se está copiando, lo cojo en el próximo repaso.")
            continue
        nuevos.append({"id": carpeta.name, "carpeta": f"bandeja/{carpeta.name}",
                       "llegada": ahora.strftime(FMT), "publicaciones": {}})
    for c in nuevos:
        log(f"Clip nuevo: '{c['id']}'")
    estado["clips"].extend(nuevos)


# ----------------------------------------------------------------- planificación

def planificar(estado, cal, ahora, tz, calendario_cambiado):
    ocupados = {red: set() for red in REDES}
    for c in estado["clips"]:
        for red, p in c["publicaciones"].items():
            if not (calendario_cambiado and p["estado"] in REPLANIFICABLES):
                ocupados[red].add(p["fecha"])

    for c in estado["clips"]:
        carpeta = BASE / c["carpeta"]
        filtro = leer_clip(carpeta)["redes"] if carpeta.exists() else set()
        deseadas = [r for r in REDES if r in cal and (filtro is None or r in filtro)]
        pubs = c["publicaciones"]
        for red in list(pubs):
            if red not in deseadas and pubs[red]["estado"] in REPLANIFICABLES:
                del pubs[red]   # la red ya no está en el calendario o en redes.txt
        for red in deseadas:
            p = pubs.get(red)
            if p and not (calendario_cambiado and p["estado"] in REPLANIFICABLES):
                continue
            fecha = siguiente_hueco(cal[red], ocupados[red], ahora, tz, zona_de(cal))
            if not fecha:
                continue
            ocupados[red].add(fecha)
            pubs[red] = {"fecha": fecha, "estado": "manual", "detalle": ""}

    # Automático solo si la red está conectada; si no, queda en la agenda para publicar a mano.
    for c in estado["clips"]:
        for red, p in c["publicaciones"].items():
            if p["estado"] in REPLANIFICABLES and a_fecha(p["fecha"], tz) > ahora:
                p["estado"] = "pendiente" if red_conectada(red) else "manual"


def red_conectada(red):
    archivo = {"youtube": BASE / "token_youtube.json", "instagram": BASE / "token_instagram.json",
               "threads": BASE / "token_threads.json", "tiktok": BASE / "token_tiktok.json",
               "facebook": BASE / "token_facebook.json"}
    return red in CONECTORES and red in archivo and archivo[red].exists()


class Aplazar(Exception):
    """Un conector pide esperar (p. ej. Threads espera a que el clip salga en Instagram)."""
    def __init__(self, motivo, desde):
        super().__init__(motivo)
        self.desde = desde


def reprogramar(estado, clip, red, cal, ahora, tz, motivo):
    ocupados = {c["publicaciones"][red]["fecha"] for c in estado["clips"] if red in c["publicaciones"]}
    fecha = siguiente_hueco(cal.get(red, []), ocupados, ahora, tz, zona_de(cal))
    p = clip["publicaciones"][red]
    if fecha:
        p["fecha"], p["detalle"] = fecha, motivo
        log(f"{red} · {clip['id']}: {motivo} Nuevo hueco: {fecha}")
    else:
        p["estado"], p["detalle"] = "caducado", motivo


# ----------------------------------------------------------------- publicación

def publicar_pendientes(estado, cfg, cal, ahora, tz, refrescar_cerrojo):
    tolerancia = timedelta(minutes=int(cfg["tolerancia_minutos"]))
    adelantado = bool(cfg.get("youtube", {}).get("subir_por_adelantado"))

    for c in estado["clips"]:
        for red, p in c["publicaciones"].items():
            if p["estado"] == "programado" and a_fecha(p["fecha"], tz) <= ahora:
                p["estado"] = "publicado"
                guardar_json(ESTADO, estado)
                continue
            if p["estado"] != "pendiente":
                continue
            fecha = a_fecha(p["fecha"], tz)
            programar_en_yt = (red == "youtube" and adelantado and fecha > ahora + timedelta(minutes=15))
            if fecha > ahora and not programar_en_yt:
                continue
            if ahora - fecha > tolerancia:
                reprogramar(estado, c, red, cal, ahora, tz,
                            f"No se publicó a las {p['fecha']} (programa apagado).")
                guardar_json(ESTADO, estado)
                continue

            clip = leer_clip(BASE / c["carpeta"])
            clip["publicaciones"] = c["publicaciones"]
            faltan = problemas_clip(clip)
            if red == "threads":   # Threads toma el vídeo de Instagram, no del PC
                faltan = [f for f in faltan if "vídeo" not in f]
            p["estado"] = "publicando"
            guardar_json(ESTADO, estado)
            log(f"Publicando '{c['id']}' en {red}...")
            try:
                if faltan:
                    raise RuntimeError(", ".join(faltan))
                resultado = CONECTORES[red](clip, cfg, textos_para(clip, red),
                                            fecha if programar_en_yt else None, refrescar_cerrojo)
                if isinstance(resultado, dict):
                    p.update(resultado.get("extra", {}))
                    resultado = resultado["detalle"]
                p["estado"] = "programado" if programar_en_yt else "publicado"
                p["detalle"] = resultado
                log(f"  OK: {resultado}")
            except Aplazar as e:
                p["estado"] = "pendiente"
                desde = a_fecha(e.desde, tz) if e.desde else ahora
                reprogramar(estado, c, red, cal, max(desde, ahora), tz, str(e))
            except Exception as e:  # noqa: BLE001 - cualquier fallo se apunta y se sigue con lo demás
                p["estado"], p["detalle"] = "error", str(e)[:400]
                log(f"  ERROR: {p['detalle']}")
            guardar_json(ESTADO, estado)


def archivar_terminados(estado, ahora, tz):
    PUBLICADOS.mkdir(exist_ok=True)
    for c in estado["clips"]:
        if not c["carpeta"].startswith("bandeja/") or not c["publicaciones"]:
            continue
        pubs = c["publicaciones"].values()
        activo = any(p["estado"] in ("pendiente", "publicando", "programado", "error") for p in pubs)
        manual_futuro = any(p["estado"] == "manual" and a_fecha(p["fecha"], tz) > ahora for p in pubs)
        origen = BASE / c["carpeta"]
        if activo or manual_futuro or not origen.exists():
            continue
        destino = PUBLICADOS / c["id"]
        if destino.exists():
            destino = PUBLICADOS / f"{c['id']}_{ahora.strftime('%Y%m%d%H%M')}"
        try:
            shutil.move(str(origen), str(destino))
            c["carpeta"] = f"publicados/{destino.name}"
            log(f"Clip '{c['id']}' terminado: movido a publicados/")
        except OSError as e:
            log(f"No pude mover '{c['id']}' a publicados ({e}); lo intento más tarde.")


# ----------------------------------------------------------------- YouTube

YT_SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


def autorizar_youtube():
    from google_auth_oauthlib.flow import InstalledAppFlow
    if not CLIENT_SECRET.exists():
        sys.exit("No encuentro client_secret.json en la carpeta del programa.")
    flujo = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET), YT_SCOPES)
    creds = flujo.run_local_server(port=0)
    TOKEN_YT.write_text(creds.to_json(), encoding="utf-8")
    print("YouTube autorizado. Ya puedes usar el publicador.")


def credenciales_youtube():
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    if not TOKEN_YT.exists():
        raise RuntimeError("YouTube sin autorizar: ejecuta  python publicador.py --autorizar-youtube")
    creds = Credentials.from_authorized_user_file(str(TOKEN_YT))
    if not creds.valid:
        try:
            creds.refresh(Request())
        except RefreshError:
            raise RuntimeError("La autorización de YouTube caducó: ejecuta  python publicador.py "
                               "--autorizar-youtube  (y publica la app en Google Cloud para que no caduque)")
        TOKEN_YT.write_text(creds.to_json(), encoding="utf-8")
    return creds


def publicar_youtube(clip, cfg, textos, publicar_en, refrescar_cerrojo):
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    ycfg = cfg.get("youtube", {})
    yt = build("youtube", "v3", credentials=credenciales_youtube(), cache_discovery=False)
    estado = {"privacyStatus": ycfg.get("privacidad", "public"),
              "selfDeclaredMadeForKids": bool(ycfg.get("para_ninos", False))}
    if publicar_en:   # se sube ya y YouTube lo hace público a su hora, aunque el PC esté apagado
        estado["privacyStatus"] = "private"
        estado["publishAt"] = publicar_en.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cuerpo = {"snippet": {"title": textos["titulo"], "description": textos["descripcion"],
                          "categoryId": str(ycfg.get("categoria", "22"))},
              "status": estado}
    if clip["etiquetas"]:
        cuerpo["snippet"]["tags"] = clip["etiquetas"]

    media = MediaFileUpload(str(clip["video"]), chunksize=8 * 1024 * 1024, resumable=True)
    peticion = yt.videos().insert(part="snippet,status", body=cuerpo, media_body=media)
    respuesta, fallos = None, 0
    while respuesta is None:
        try:
            progreso, respuesta = peticion.next_chunk()
            fallos = 0
            refrescar_cerrojo()
            if progreso:
                print(f"    subido {int(progreso.progress() * 100)}%", flush=True)
        except HttpError as e:
            if e.resp.status not in (500, 502, 503, 504) or fallos >= 5:
                raise RuntimeError(f"YouTube rechazó la subida: {motivo_http(e)}")
            fallos += 1
            time.sleep(2 ** fallos)
        except (ConnectionError, TimeoutError, OSError):
            if fallos >= 5:
                raise
            fallos += 1
            time.sleep(2 ** fallos)

    video_id = respuesta["id"]
    nota = ""
    mini = clip["miniatura"]
    if mini:
        if mini.stat().st_size > 2 * 1024 * 1024:
            nota = " (miniatura NO aplicada: pesa más de 2 MB)"
        else:
            try:
                yt.thumbnails().set(videoId=video_id, media_body=MediaFileUpload(str(mini))).execute()
            except HttpError as e:
                nota = f" (miniatura NO aplicada: {motivo_http(e)})"
    if publicar_en:
        return f"https://youtu.be/{video_id} (programado en YouTube){nota}"
    return f"https://youtu.be/{video_id}{nota}"


def motivo_http(e):
    try:
        datos = json.loads(e.content.decode("utf-8"))
        err = datos["error"]
        motivo = err.get("errors", [{}])[0].get("reason", "")
        return f"{err.get('message', '')} [{motivo}]".strip()
    except Exception:  # noqa: BLE001
        return str(e)


# ----------------------------------------------------------------- conversión de vídeo

def preparar_video(clip, red):
    """Convierte el vídeo a MP4 H.264/AAC estándar (lo que exigen Instagram, Threads y TikTok).
    Necesita ffmpeg; si no está instalado, devuelve el original."""
    import subprocess
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return clip["video"], False
    destino = clip["carpeta"] / f".{red}.mp4"
    if destino.exists() and destino.stat().st_mtime >= clip["video"].stat().st_mtime:
        return destino, True
    log(f"  Convirtiendo el vídeo al formato de {red} (puede tardar un poco)...")
    orden = [ffmpeg, "-y", "-loglevel", "error", "-i", str(clip["video"]),
             "-map", "0:v:0", "-map", "0:a:0?",
             "-vf", "scale='min(1080,iw)':-2,fps=30,format=yuv420p",
             "-c:v", "libx264", "-preset", "medium", "-crf", "21", "-profile:v", "high",
             "-maxrate", "20M", "-bufsize", "40M", "-g", "60",
             "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
             "-movflags", "+faststart", str(destino)]
    r = subprocess.run(orden, capture_output=True, text=True, errors="replace")
    if r.returncode != 0:
        destino.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg no pudo convertir el vídeo: {r.stderr.strip()[-300:]}")
    return destino, True


# ----------------------------------------------------------------- Instagram (Reels)

TOKEN_IG = BASE / "token_instagram.json"
IG_API = "https://graph.instagram.com"
FB_API = "https://graph.facebook.com"


def ig_error(r):
    try:
        e = r.json().get("error", {})
        texto = f"{e.get('message', r.text[:200])} (código {e.get('code', r.status_code)})"
    except ValueError:
        texto = f"HTTP {r.status_code}: {r.text[:200]}"
    return re.sub(r"(EAA|IG|TH|act\.)[A-Za-z0-9.!_-]{10,}", "[token oculto]", texto)


def conectar_instagram(archivo=None):
    import getpass
    import requests
    archivo, token = leer_token_temporal(archivo, ("EAA", "IG"))

    if token.startswith("IG"):   # token de "inicio de sesión de Instagram" (apps antiguas)
        r = requests.get(f"{IG_API}/me", params={"fields": "user_id,username,account_type",
                                                 "access_token": token}, timeout=30)
        if r.status_code != 200:
            sys.exit(f"Instagram no acepta ese token: {ig_error(r)}")
        d = r.json()
        guardar_json(TOKEN_IG, {"api": IG_API, "token": token, "usuario": d.get("username", ""),
                                "usuario_id": str(d.get("user_id") or d["id"]), "renovado": time.time()})
        print(f"Instagram conectado: @{d.get('username', '?')}")
        return borrar_temporal(archivo)

    # Token de usuario del sistema (inicio de sesión unificado / Facebook): no caduca.
    r = requests.get(f"{FB_API}/me", params={"access_token": token}, timeout=30)
    if r.status_code != 200:
        sys.exit(f"Meta no acepta ese token: {ig_error(r)}")
    cuentas = buscar_cuentas_instagram(token)
    if not cuentas:
        print("\nNo encuentro la cuenta de Instagram automáticamente.")
        print("Escribe el número que aparece después de 'business_id=' en la dirección de")
        print("developers.facebook.com (o deja vacío para cancelar).")
        negocio = input("business_id: ").strip()
        if negocio:
            cuentas = buscar_cuentas_instagram(token, negocio)
    if not cuentas:
        print("\nTampoco la encuentro así. Último intento: en business.facebook.com/settings ve a")
        print("Cuentas > Cuentas de Instagram, haz clic en tu cuenta y copia su 'Identificador'.")
        ig_id = input("Identificador de la cuenta de Instagram (vacío para cancelar): ").strip()
        if ig_id:
            r = requests.get(f"{FB_API}/{ig_id}", params={"fields": "id,username",
                                                          "access_token": token}, timeout=30)
            if r.status_code == 200 and r.json().get("username"):
                cuentas = [(r.json()["id"], r.json()["username"])]
            else:
                print(f"Ese identificador no funciona con este token: {ig_error(r)}")
    if not cuentas:
        sys.exit("\nEl token no tiene acceso a ninguna cuenta de Instagram. Revisa que en "
                 "'Usuarios del sistema > Asignar activos' le diste tu cuenta de Instagram (y la "
                 "página de Facebook vinculada, si tienes) y que el token incluye "
                 "instagram_basic e instagram_content_publish.")
    if len(cuentas) > 1:
        for i, (cid, nombre) in enumerate(cuentas, 1):
            print(f"  {i}. @{nombre}")
        elegida = cuentas[int(input("¿Cuál uso? Número: ").strip()) - 1]
    else:
        elegida = cuentas[0]
    guardar_json(TOKEN_IG, {"api": FB_API, "token": token, "usuario_id": elegida[0],
                            "usuario": elegida[1], "renovado": time.time()})
    print(f"Instagram conectado: @{elegida[1]}")
    borrar_temporal(archivo)


def leer_token_temporal(archivo, prefijos):
    """Lee el token de token_temporal.txt (o lo pide). Se queda solo con el primero aunque se
    haya pegado varias veces o con basura alrededor."""
    import getpass
    archivo = Path(archivo) if archivo else BASE / "token_temporal.txt"
    if archivo.exists():
        bruto = leer_texto(archivo)
        print(f"Leo el token de {archivo.name}")
    else:
        print("Pega el identificador de acceso (token) UNA sola vez y pulsa Intro.")
        print("(No se verá mientras lo pegas; es normal.)")
        print("Consejo: es más fácil guardarlo en token_temporal.txt dentro de esta carpeta.")
        bruto = getpass.getpass("Token: ")
    alternativas = "|".join(prefijos)
    m = re.search(rf"((?:{alternativas})[A-Za-z0-9]{{20,}}?)(?=(?:{alternativas})[A-Z0-9]|[^A-Za-z0-9]|$)",
                  bruto)
    if not m:
        sys.exit(f"No veo ningún token válido (tiene que empezar por {' o '.join(prefijos)}).")
    return archivo, m.group(1)


def borrar_temporal(archivo):
    if archivo.exists():
        archivo.unlink()
        print(f"He borrado {archivo.name} por seguridad (el programa ya guardó el token).")


def buscar_cuentas_instagram(token, negocio=None):
    """Devuelve [(id, usuario)] de las cuentas de Instagram a las que llega el token."""
    import requests
    encontradas = {}

    def pedir(ruta, params):
        try:
            r = requests.get(f"{FB_API}/{ruta}", params={**params, "access_token": token}, timeout=30)
            return r.json().get("data", []) if r.status_code == 200 else []
        except (requests.RequestException, ValueError):
            return []

    for pagina in pedir("me/accounts", {"fields": "instagram_business_account{id,username}"}):
        ig = pagina.get("instagram_business_account")
        if ig:
            encontradas[ig["id"]] = ig.get("username", ig["id"])
    negocios = [negocio] if negocio else [n["id"] for n in pedir("me/businesses", {"fields": "id"})]
    for n in negocios:
        for edge in ("instagram_business_accounts", "owned_instagram_accounts"):
            for ig in pedir(f"{n}/{edge}", {"fields": "id,username"}):
                encontradas.setdefault(ig["id"], ig.get("username", ig["id"]))
    return list(encontradas.items())


def credenciales_instagram():
    import requests
    if not TOKEN_IG.exists():
        raise RuntimeError("Instagram sin conectar: ejecuta  python publicador.py --conectar-instagram")
    datos = json.loads(TOKEN_IG.read_text(encoding="utf-8"))
    datos.setdefault("api", IG_API)
    # Solo los tokens de Instagram caducan (60 días): se renuevan solos una vez al día.
    if datos["api"] == IG_API and time.time() - datos.get("renovado", 0) > 24 * 3600:
        r = requests.get(f"{IG_API}/refresh_access_token",
                         params={"grant_type": "ig_refresh_token", "access_token": datos["token"]},
                         timeout=30)
        if r.status_code == 200 and r.json().get("access_token"):
            datos.update(token=r.json()["access_token"], renovado=time.time())
            guardar_json(TOKEN_IG, datos)
        elif r.status_code in (400, 401):
            raise RuntimeError("El token de Instagram caducó o no es válido: genera uno nuevo y "
                               f"ejecuta  python publicador.py --conectar-instagram  ({ig_error(r)})")
    return datos


def publicar_instagram(clip, cfg, textos, publicar_en, refrescar_cerrojo):
    import requests
    icfg = cfg.get("instagram", {})
    cred = credenciales_instagram()
    token, uid, api = cred["token"], cred["usuario_id"], cred["api"]

    # 1) Crear el contenedor del Reel (subida desde el PC, sin necesidad de URL pública)
    params = {"media_type": "REELS", "upload_type": "resumable", "caption": textos["texto"],
              "share_to_feed": "true" if icfg.get("compartir_en_feed", True) else "false",
              "thumb_offset": str(int(float(icfg.get("portada_segundo", 0)) * 1000)),
              "access_token": token}
    r = requests.post(f"{api}/{uid}/media", data=params, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"Instagram no creó el Reel: {ig_error(r)}")
    contenedor, uri = r.json()["id"], r.json().get("uri")
    if not uri:
        raise RuntimeError("Instagram no devolvió la dirección de subida.")

    # 2) Subir el vídeo (convertido al formato exacto que pide Instagram, si hay ffmpeg)
    video, convertido = preparar_video(clip, "instagram")
    tam = video.stat().st_size
    with open(video, "rb") as f:
        r = requests.post(uri, data=f, timeout=3600, headers={
            "Authorization": f"OAuth {token}", "offset": "0", "file_size": str(tam),
            "Content-Type": "application/octet-stream"})
    if r.status_code != 200:
        consejo = "" if convertido else (
            " | Suele ser el formato del vídeo. Instala ffmpeg (en PowerShell:  winget install "
            "--id Gyan.FFmpeg -e  y luego cierra y abre PowerShell) y el programa lo convertirá solo.")
        raise RuntimeError(f"Instagram rechazó el vídeo: {ig_error(r)}{consejo}")
    refrescar_cerrojo()

    # 3) Esperar a que Instagram procese el vídeo (puede tardar unos minutos)
    for _ in range(90):
        time.sleep(10)
        refrescar_cerrojo()
        r = requests.get(f"{api}/{contenedor}", timeout=30,
                         params={"fields": "status_code,status", "access_token": token})
        estado = r.json().get("status_code") if r.status_code == 200 else None
        if estado == "FINISHED":
            break
        if estado in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram no pudo procesar el vídeo: {r.json().get('status', estado)}. "
                               "Revisa formato: MP4/MOV, vertical 9:16, de 3 s a 15 min.")
    else:
        raise RuntimeError("Instagram tardó más de 15 minutos en procesar el vídeo.")

    # 4) Publicar
    r = requests.post(f"{api}/{uid}/media_publish", timeout=60,
                      data={"creation_id": contenedor, "access_token": token})
    if r.status_code != 200:
        raise RuntimeError(f"Instagram no publicó el Reel: {ig_error(r)}")
    media_id = r.json()["id"]
    enlace = f"Reel publicado (id {media_id})"
    r = requests.get(f"{api}/{media_id}", params={"fields": "permalink", "access_token": token},
                     timeout=30)
    if r.status_code == 200 and r.json().get("permalink"):
        enlace = r.json()["permalink"]
    if clip["miniatura"]:
        enlace += f" (portada: fotograma del segundo {icfg.get('portada_segundo', 0)})"
    return {"detalle": enlace, "extra": {"media_id": media_id}}


# ----------------------------------------------------------------- Threads

TOKEN_TH = BASE / "token_threads.json"
TH_API = "https://graph.threads.net/v1.0"


def conectar_threads(archivo=None):
    import requests
    archivo, token = leer_token_temporal(archivo, ("TH",))
    r = requests.get(f"{TH_API}/me", params={"fields": "id,username", "access_token": token}, timeout=30)
    if r.status_code != 200:
        sys.exit(f"Threads no acepta ese token: {ig_error(r)}")
    d = r.json()
    # Si el token es de corta duración (1 h) se cambia por uno de 60 días, que luego se renueva solo.
    import getpass
    print("\nSi tienes a mano la 'Clave secreta de la app de Threads' pégala para asegurar que el")
    print("token dure 60 días (Casos de uso > Threads > Configuración). Si no, pulsa Intro.")
    secreto = getpass.getpass("Clave secreta (no se verá): ").strip()
    if secreto:
        largo = requests.get("https://graph.threads.net/access_token", timeout=30, params={
            "grant_type": "th_exchange_token", "client_secret": secreto, "access_token": token})
        if largo.status_code == 200 and largo.json().get("access_token"):
            token = largo.json()["access_token"]
            print("Token cambiado por uno de 60 días.")
    guardar_json(TOKEN_TH, {"token": token, "usuario_id": d["id"], "usuario": d.get("username", ""),
                            "renovado": time.time()})
    print(f"Threads conectado: @{d.get('username', '?')}")
    borrar_temporal(archivo)


def credenciales_threads():
    import requests
    if not TOKEN_TH.exists():
        raise RuntimeError("Threads sin conectar: ejecuta  python publicador.py --conectar-threads")
    datos = json.loads(TOKEN_TH.read_text(encoding="utf-8"))
    if time.time() - datos.get("renovado", 0) > 24 * 3600:   # 60 días; se renueva cada día
        r = requests.get("https://graph.threads.net/refresh_access_token", timeout=30,
                         params={"grant_type": "th_refresh_token", "access_token": datos["token"]})
        if r.status_code == 200 and r.json().get("access_token"):
            datos.update(token=r.json()["access_token"], renovado=time.time())
            guardar_json(TOKEN_TH, datos)
        elif r.status_code in (400, 401):
            raise RuntimeError("El token de Threads caducó: genera uno nuevo y ejecuta  "
                               f"python publicador.py --conectar-threads  ({ig_error(r)})")
    return datos


def url_video_instagram(clip):
    """Threads solo acepta vídeos desde una dirección de internet: usa la del Reel ya publicado."""
    import requests
    ig = clip.get("publicaciones", {}).get("instagram")
    if not ig:
        raise RuntimeError("Threads necesita que el clip vaya también a Instagram (de ahí toma "
                           "el vídeo). Añade instagram al calendario o a redes.txt.")
    if ig["estado"] in ("pendiente", "publicando"):
        raise Aplazar("Espero a que el clip salga antes en Instagram.", ig["fecha"])
    if ig["estado"] != "publicado":
        raise RuntimeError(f"El clip no se publicó en Instagram (estado: {ig['estado']}), así que "
                           "Threads no tiene de dónde tomar el vídeo.")
    if not ig.get("media_id"):
        ig["media_id"] = buscar_media_instagram(ig.get("detalle", ""))
    cred = credenciales_instagram()
    r = requests.get(f"{cred['api']}/{ig['media_id']}", timeout=30,
                     params={"fields": "media_url", "access_token": cred["token"]})
    url = r.json().get("media_url") if r.status_code == 200 else None
    if not url:
        raise RuntimeError(f"Instagram no da la dirección del vídeo ({ig_error(r)}). Pasa a veces "
                           "con música con derechos.")
    return url


def buscar_media_instagram(detalle):
    """Para Reels publicados con versiones antiguas: encuentra su id a partir del enlace guardado."""
    import requests
    m = re.search(r"instagram\.com/(?:reel|p)/([A-Za-z0-9_-]+)", detalle)
    if not m:
        raise RuntimeError("No encuentro el enlace del Reel de este clip en Instagram.")
    codigo = m.group(1)
    cred = credenciales_instagram()
    url = f"{cred['api']}/{cred['usuario_id']}/media"
    params = {"fields": "id,permalink", "limit": 50, "access_token": cred["token"]}
    for _ in range(4):   # hasta 200 publicaciones recientes
        r = requests.get(url, params=params, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"No pude buscar el Reel en Instagram: {ig_error(r)}")
        datos = r.json()
        for media in datos.get("data", []):
            if codigo in media.get("permalink", ""):
                return media["id"]
        url = datos.get("paging", {}).get("next")
        params = None
        if not url:
            break
    raise RuntimeError("No encuentro ese Reel entre tus publicaciones recientes de Instagram.")


def publicar_threads(clip, cfg, textos, publicar_en, refrescar_cerrojo):
    import requests
    cred = credenciales_threads()
    token, uid = cred["token"], cred["usuario_id"]
    video_url = url_video_instagram(clip)
    r = requests.post(f"{TH_API}/{uid}/threads", timeout=60, data={
        "media_type": "VIDEO", "video_url": video_url, "text": textos["texto"], "access_token": token})
    if r.status_code != 200:
        raise RuntimeError(f"Threads no creó la publicación: {ig_error(r)}")
    contenedor = r.json()["id"]
    for _ in range(90):
        time.sleep(10)
        refrescar_cerrojo()
        r = requests.get(f"{TH_API}/{contenedor}", timeout=30,
                         params={"fields": "status,error_message", "access_token": token})
        estado = r.json().get("status") if r.status_code == 200 else None
        if estado == "FINISHED":
            break
        if estado in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Threads no pudo procesar el vídeo: {r.json().get('error_message', estado)}")
    else:
        raise RuntimeError("Threads tardó más de 15 minutos en procesar el vídeo.")
    r = requests.post(f"{TH_API}/{uid}/threads_publish", timeout=60,
                      data={"creation_id": contenedor, "access_token": token})
    if r.status_code != 200:
        raise RuntimeError(f"Threads no publicó: {ig_error(r)}")
    post_id = r.json()["id"]
    r = requests.get(f"{TH_API}/{post_id}", params={"fields": "permalink", "access_token": token},
                     timeout=30)
    return (r.json().get("permalink") if r.status_code == 200 else None) or f"Publicado (id {post_id})"


# ----------------------------------------------------------------- TikTok

TOKEN_TT = BASE / "token_tiktok.json"
TT_API = "https://open.tiktokapis.com/v2"
TT_PUERTO = 8765
TT_REDIRECCION = f"http://localhost:{TT_PUERTO}/callback/"


def conectar_tiktok():
    import getpass
    import secrets
    import webbrowser
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs, urlencode, urlparse
    import requests

    previo = json.loads(TOKEN_TT.read_text(encoding="utf-8")) if TOKEN_TT.exists() else {}
    print("Pega cada dato con CLIC DERECHO (Ctrl+V a veces no funciona en PowerShell).")
    clave = previo.get("client_key", "")
    while not clave:
        clave = input("Client key de tu app de TikTok (se verá al pegarla): ").strip()
        if not clave:
            print("  Está vacía: no se pegó nada. Prueba con clic derecho.")
    secreto = previo.get("client_secret", "")
    while not secreto:
        secreto = getpass.getpass("Client secret (NO se verá; pega una vez y pulsa Intro): ").strip()
        if not secreto:
            print("  Está vacío: no se pegó nada. Prueba con clic derecho.")
    clave, secreto = sin_repetir(clave), sin_repetir(secreto)
    print(f"  Client key recibida: {clave[:4]}…{clave[-2:]} ({len(clave)} caracteres)")
    print(f"  Client secret recibido: {len(secreto)} caracteres")
    verificador = secrets.token_urlsafe(48)
    reto = hashlib.sha256(verificador.encode()).hexdigest()   # TikTok (escritorio) lo pide en hex
    estado = secrets.token_urlsafe(16)
    url = "https://www.tiktok.com/v2/auth/authorize/?" + urlencode({
        "client_key": clave, "scope": "user.info.basic,video.publish", "response_type": "code",
        "redirect_uri": TT_REDIRECCION, "state": estado,
        "code_challenge": reto, "code_challenge_method": "S256"})
    recibido = {}

    class Manejador(BaseHTTPRequestHandler):
        def do_GET(self):
            q = parse_qs(urlparse(self.path).query)
            recibido.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("<h2>Listo. Ya puedes cerrar esta pestaña y volver a PowerShell.</h2>"
                             .encode("utf-8"))

        def log_message(self, *a):
            pass

    print("Se abrirá el navegador: entra con tu cuenta de TikTok y pulsa Autorizar.")
    servidor = HTTPServer(("localhost", TT_PUERTO), Manejador)
    webbrowser.open(url)
    while "code" not in recibido and "error" not in recibido:
        servidor.handle_request()
    servidor.server_close()
    if "error" in recibido or recibido.get("state") != estado:
        sys.exit(f"TikTok no autorizó: {recibido.get('error_description') or recibido.get('error', 'estado no coincide')}")
    r = requests.post(f"{TT_API}/oauth/token/", timeout=30, data={
        "client_key": clave, "client_secret": secreto, "code": recibido["code"],
        "grant_type": "authorization_code", "redirect_uri": TT_REDIRECCION, "code_verifier": verificador})
    d = r.json()
    if r.status_code != 200 or "access_token" not in d:
        sys.exit(f"TikTok no dio el token: {d.get('error_description') or d}")
    guardar_tiktok(clave, secreto, d)
    print("TikTok conectado.")


def sin_repetir(texto):
    """Si se pegó varias veces lo mismo (abcabcabc), se queda con una sola copia."""
    texto = re.sub(r"\s+", "", texto)
    for n in range(8, len(texto) // 2 + 1):
        if len(texto) % n == 0 and texto == texto[:n] * (len(texto) // n):
            return texto[:n]
    return texto


def guardar_tiktok(clave, secreto, d):
    ahora = time.time()
    guardar_json(TOKEN_TT, {"client_key": clave, "client_secret": secreto,
                            "token": d["access_token"], "caduca": ahora + int(d.get("expires_in", 86400)),
                            "refresh": d["refresh_token"],
                            "refresh_caduca": ahora + int(d.get("refresh_expires_in", 31536000)),
                            "open_id": d.get("open_id", "")})


def credenciales_tiktok():
    import requests
    if not TOKEN_TT.exists():
        raise RuntimeError("TikTok sin conectar: ejecuta  python publicador.py --conectar-tiktok")
    datos = json.loads(TOKEN_TT.read_text(encoding="utf-8"))
    if time.time() > datos["caduca"] - 600:   # el token dura 24 h: se renueva solo
        r = requests.post(f"{TT_API}/oauth/token/", timeout=30, data={
            "client_key": datos["client_key"], "client_secret": datos["client_secret"],
            "grant_type": "refresh_token", "refresh_token": datos["refresh"]})
        d = r.json()
        if r.status_code != 200 or "access_token" not in d:
            raise RuntimeError("La conexión con TikTok caducó: ejecuta  python publicador.py "
                               f"--conectar-tiktok  ({d.get('error_description', d)})")
        guardar_tiktok(datos["client_key"], datos["client_secret"], d)
        datos = json.loads(TOKEN_TT.read_text(encoding="utf-8"))
    return datos


def tt_post(ruta, token, cuerpo):
    import requests
    r = requests.post(f"{TT_API}/{ruta}", json=cuerpo, timeout=60, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"})
    try:
        d = r.json()
    except ValueError:
        raise RuntimeError(f"TikTok respondió HTTP {r.status_code}")
    err = d.get("error", {})
    if r.status_code != 200 or (err.get("code") not in (None, "ok")):
        raise RuntimeError(f"TikTok: {err.get('message') or err.get('code') or r.status_code}")
    return d.get("data", {})


def publicar_tiktok(clip, cfg, textos, publicar_en, refrescar_cerrojo):
    import requests
    tcfg = cfg.get("tiktok", {})
    token = credenciales_tiktok()["token"]
    info = tt_post("post/publish/creator_info/query/", token, {})
    opciones = info.get("privacy_level_options", [])
    deseada = tcfg.get("privacidad", "PUBLIC_TO_EVERYONE")
    privacidad = deseada if deseada in opciones else (opciones[0] if opciones else "SELF_ONLY")

    video, _ = preparar_video(clip, "tiktok")
    tam = video.stat().st_size
    MB = 1024 * 1024
    trozo = tam if tam <= 64 * MB else 10 * MB
    n_trozos = max(1, tam // trozo)
    datos = tt_post("post/publish/video/init/", token, {
        "post_info": {"title": textos["texto"], "privacy_level": privacidad,
                      "disable_comment": False, "disable_duet": False, "disable_stitch": False,
                      "video_cover_timestamp_ms": int(float(tcfg.get("portada_segundo", 0)) * 1000)},
        "source_info": {"source": "FILE_UPLOAD", "video_size": tam,
                        "chunk_size": trozo, "total_chunk_count": n_trozos}})
    publish_id, upload_url = datos["publish_id"], datos["upload_url"]

    with open(video, "rb") as f:
        for i in range(n_trozos):
            inicio = i * trozo
            fin = tam - 1 if i == n_trozos - 1 else inicio + trozo - 1   # el último lleva el resto
            f.seek(inicio)
            cuerpo = f.read(fin - inicio + 1)
            r = requests.put(upload_url, data=cuerpo, timeout=600, headers={
                "Content-Type": "video/mp4", "Content-Length": str(len(cuerpo)),
                "Content-Range": f"bytes {inicio}-{fin}/{tam}"})
            if r.status_code not in (200, 201, 206):
                raise RuntimeError(f"TikTok rechazó la subida (HTTP {r.status_code})")
            refrescar_cerrojo()

    for _ in range(90):
        time.sleep(10)
        refrescar_cerrojo()
        d = tt_post("post/publish/status/fetch/", token, {"publish_id": publish_id})
        estado = d.get("status")
        if estado == "PUBLISH_COMPLETE":
            ids = d.get("publicaly_available_post_id") or []
            nota = "" if privacidad == "PUBLIC_TO_EVERYONE" else f" (privacidad: {privacidad})"
            return (f"https://www.tiktok.com/video/{ids[0]}" if ids else f"Publicado en TikTok") + nota
        if estado == "FAILED":
            raise RuntimeError(f"TikTok no pudo publicarlo: {d.get('fail_reason', 'desconocido')}")
    raise RuntimeError("TikTok tardó más de 15 minutos en procesar el vídeo.")


# ----------------------------------------------------------------- Facebook (página)

TOKEN_FB = BASE / "token_facebook.json"


def conectar_facebook(archivo=None):
    """Usa el token del usuario del sistema de Meta (el mismo tipo que el de Instagram)."""
    import requests
    archivo_tmp = Path(archivo) if archivo else BASE / "token_temporal.txt"
    if archivo_tmp.exists() or archivo:
        archivo_tmp, token = leer_token_temporal(archivo, ("EAA",))
    elif TOKEN_IG.exists() and json.loads(TOKEN_IG.read_text(encoding="utf-8")).get("api") == FB_API:
        print("Uso el token de Meta que ya tienes guardado para Instagram.")
        token, archivo_tmp = json.loads(TOKEN_IG.read_text(encoding="utf-8"))["token"], None
    else:
        archivo_tmp, token = leer_token_temporal(None, ("EAA",))
    r = requests.get(f"{FB_API}/me/accounts", timeout=30,
                     params={"fields": "id,name,access_token,tasks", "access_token": token})
    paginas = r.json().get("data", []) if r.status_code == 200 else []
    if not paginas:
        detalle = ig_error(r) if r.status_code != 200 else "no tiene ninguna página asignada"
        sys.exit("\nEl token no llega a ninguna página de Facebook (" + detalle + ").\n"
                 "Revisa: 1) la página está en tu negocio y asignada al usuario del sistema con "
                 "Control total; 2) el token se generó con pages_show_list, pages_read_engagement "
                 "y pages_manage_posts. Genera uno nuevo, guárdalo en token_temporal.txt y repite.")
    if len(paginas) > 1:
        for i, pg in enumerate(paginas, 1):
            print(f"  {i}. {pg['name']}")
        elegida = paginas[int(input("¿En qué página publico? Número: ").strip()) - 1]
    else:
        elegida = paginas[0]
    guardar_json(TOKEN_FB, {"pagina_id": elegida["id"], "pagina": elegida["name"],
                            "token": elegida["access_token"]})
    print(f"Facebook conectado: página '{elegida['name']}'")
    if archivo_tmp:
        borrar_temporal(archivo_tmp)


def publicar_facebook(clip, cfg, textos, publicar_en, refrescar_cerrojo):
    import requests
    if not TOKEN_FB.exists():
        raise RuntimeError("Facebook sin conectar: ejecuta  python publicador.py --conectar-facebook")
    cred = json.loads(TOKEN_FB.read_text(encoding="utf-8"))
    datos = {"access_token": cred["token"], "title": textos["titulo"],
             "description": textos["texto"], "published": "true"}
    nota = ""
    archivos = {"source": (clip["video"].name, open(clip["video"], "rb"), "video/mp4")}
    mini = clip["miniatura"]
    if mini and mini.stat().st_size <= 10 * 1024 * 1024:
        tipo = "image/png" if mini.suffix.lower() == ".png" else "image/jpeg"
        archivos["thumb"] = (mini.name, open(mini, "rb"), tipo)
    elif mini:
        nota = " (miniatura NO aplicada: pesa más de 10 MB)"
    try:
        r = requests.post(f"https://graph-video.facebook.com/{cred['pagina_id']}/videos",
                          data=datos, files=archivos, timeout=3600)
    finally:
        for _, f, _ in archivos.values():
            f.close()
    refrescar_cerrojo()
    if r.status_code != 200 or "id" not in r.json():
        raise RuntimeError(f"Facebook rechazó el vídeo: {ig_error(r)}")
    return f"https://www.facebook.com/{cred['pagina_id']}/videos/{r.json()['id']}{nota}"


# Redes con publicación automática. Las que no estén aquí se planifican en la
# agenda como "manual" (con su texto preparado) hasta que se conecten.
CONECTORES = {"youtube": publicar_youtube, "instagram": publicar_instagram,
              "threads": publicar_threads, "tiktok": publicar_tiktok,
              "facebook": publicar_facebook}


# ----------------------------------------------------------------- agenda

def escribir_agenda(estado, ahora, tz, mostrar=12):
    filas = []
    for c in estado["clips"]:
        clip = leer_clip(BASE / c["carpeta"]) if (BASE / c["carpeta"]).exists() else None
        for red, p in c["publicaciones"].items():
            fecha = a_fecha(p["fecha"], tz)
            if fecha < ahora - timedelta(days=14):
                continue
            texto = ""
            if clip:
                t = textos_para(clip, red)
                texto = t.get("texto") or f"{t['titulo']}\n\n{t['descripcion']}"
            filas.append([p["fecha"], NOMBRE_DIA[fecha.weekday()], red, c["id"],
                          p["estado"], p["detalle"], texto])
    filas.sort()
    try:
        with open(AGENDA, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(["fecha_hora", "dia", "red", "clip", "estado", "detalle", "texto"])
            w.writerows(filas)
    except PermissionError:
        log("No pude actualizar agenda.csv (¿está abierta en Excel?). Ciérrala y se actualizará sola.")

    proximas = [f for f in filas if f[4] in ("pendiente", "manual", "programado")
                and a_fecha(f[0], tz) >= ahora - timedelta(minutes=5)]
    errores = [f for f in filas if f[4] in ("error", "caducado")]
    hechas = [f for f in filas if f[4] == "publicado"
              and a_fecha(f[0], tz) >= ahora - timedelta(days=2)]
    if hechas:
        print("\nPublicado (últimos 2 días):")
        for f in hechas:
            print(f"  {f[1]:<9} {f[0]}  {f[2]:<9} {f[3]}  -> {f[5]}")
    print("\nPróximas publicaciones:")
    if not proximas:
        print("  (ninguna; deja clips en la carpeta 'bandeja')")
    for f in proximas[:mostrar]:
        marca = {"manual": "  <- publicar a mano", "programado": "  (ya subido a YouTube)"}.get(f[4], "")
        print(f"  {f[1]:<9} {f[0]}  {f[2]:<9} {f[3]}{marca}")
    if len(proximas) > mostrar:
        print(f"  ... y {len(proximas) - mostrar} más en agenda.csv")
    for f in errores:
        print(f"  [{f[4].upper()}] {f[0]} {f[2]} {f[3]}: {f[5]}")
    print()


# ----------------------------------------------------------------- ciclo

class Cerrojo:
    """Evita que dos copias del programa publiquen a la vez (y dupliquen vídeos)."""

    def __enter__(self):
        for _ in range(2):
            try:
                fd = os.open(CERROJO, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return self
            except FileExistsError:
                if time.time() - CERROJO.stat().st_mtime > CERROJO_CADUCA:
                    CERROJO.unlink(missing_ok=True)
                    continue
                raise SystemExit("Ya hay otra copia del publicador trabajando. Salgo sin hacer nada.")
        raise SystemExit("No pude crear el cerrojo.")

    def refrescar(self):
        try:
            os.utime(CERROJO)
        except OSError:
            pass

    def __exit__(self, *exc):
        CERROJO.unlink(missing_ok=True)


def cargar_estado():
    if ESTADO.exists():
        return json.loads(ESTADO.read_text(encoding="utf-8"))
    return {"calendario_huella": None, "clips": []}


def ciclo(cfg, cerrojo, publicar=True, avisar=True, mostrar=True):
    tz = ZoneInfo(cfg["zona_horaria"])
    ahora = datetime.now(tz)
    try:
        cal, huella = cargar_calendario()
    except ValueError as e:
        log(str(e))
        return
    estado = cargar_estado()

    for c in estado["clips"]:   # subidas cortadas a medias (apagón, cierre de la ventana...)
        for red, p in c["publicaciones"].items():
            if p["estado"] == "publicando":
                p["estado"] = "error"
                p["detalle"] = ("Se interrumpió durante la subida. Comprueba si llegó a publicarse; "
                                "si no, usa --reintentar.")

    escanear_bandeja(estado, ahora, avisar)
    cambiado = estado.get("calendario_huella") not in (None, huella)
    if cambiado:
        log("Calendario nuevo detectado: replanifico todo lo pendiente.")
    planificar(estado, cal, ahora, tz, cambiado)
    estado["calendario_huella"] = huella
    guardar_json(ESTADO, estado)

    if publicar:
        publicar_pendientes(estado, cfg, cal, ahora, tz, cerrojo.refrescar)
        archivar_terminados(estado, datetime.now(tz), tz)
        guardar_json(ESTADO, estado)
    if mostrar:
        escribir_agenda(estado, datetime.now(tz), tz)
    else:
        escribir_agenda_silencioso(estado, tz)


def escribir_agenda_silencioso(estado, tz):
    import contextlib
    with contextlib.redirect_stdout(io.StringIO()):
        escribir_agenda(estado, datetime.now(tz), tz)


def cambiar_calendario(ruta):
    ruta = Path(ruta)
    if not ruta.is_absolute():
        ruta = (Path.cwd() / ruta).resolve()
    try:
        cargar_calendario(ruta)
    except ValueError as e:
        sys.exit(f"No cambio el calendario:\n{e}")
    if ruta == CALENDARIO.resolve():
        print("Ese ya es el calendario actual.")
        return
    if CALENDARIO.exists():
        shutil.copy2(CALENDARIO, BASE / "calendario_anterior.csv")
    shutil.copy2(ruta, CALENDARIO)
    print(f"Calendario cambiado (el anterior queda en calendario_anterior.csv).")


def reintentar(cfg):
    tz = ZoneInfo(cfg["zona_horaria"])
    estado = cargar_estado()
    ahora = datetime.now(tz).strftime(FMT)
    n = 0
    for c in estado["clips"]:
        for red, p in c["publicaciones"].items():
            if p["estado"] in ("error", "caducado"):
                p.update(fecha=ahora, estado="pendiente", detalle="Reintento manual")
                n += 1
    guardar_json(ESTADO, estado)
    print(f"{n} publicación(es) marcadas para reintentar ahora.")


def publicar_ahora(cfg, clip_id, red):
    tz = ZoneInfo(cfg["zona_horaria"])
    estado = cargar_estado()
    clip = next((c for c in estado["clips"] if c["id"] == clip_id), None)
    if not clip:
        sys.exit(f"No conozco el clip '{clip_id}'. Ejecuta primero  python publicador.py --agenda  "
                 "y usa el nombre que sale en la agenda.")
    p = clip["publicaciones"].get(red)
    if not p:
        sys.exit(f"'{clip_id}' no tiene hueco en {red} (¿está {red} en el calendario y en redes.txt?).")
    if p["estado"] in ("publicado", "programado", "publicando"):
        sys.exit(f"'{clip_id}' ya está {p['estado']} en {red}: {p['detalle']}")
    if not red_conectada(red):
        sys.exit(f"{red} no está conectada todavía.")
    p.update(fecha=datetime.now(tz).strftime(FMT), estado="pendiente", detalle="Publicación inmediata")
    guardar_json(ESTADO, estado)
    print(f"Publico '{clip_id}' en {red} ahora mismo (su hueco del calendario queda libre).")


def main():
    ap = argparse.ArgumentParser(description="Publicador semanal de clips")
    ap.add_argument("--autorizar-youtube", action="store_true")
    ap.add_argument("--conectar-instagram", nargs="?", const="", metavar="ARCHIVO",
                    help="guarda el token de Instagram (lo lee de token_temporal.txt si existe)")
    ap.add_argument("--conectar-threads", nargs="?", const="", metavar="ARCHIVO",
                    help="guarda el token de Threads (lo lee de token_temporal.txt si existe)")
    ap.add_argument("--conectar-tiktok", action="store_true", help="conecta tu cuenta de TikTok")
    ap.add_argument("--conectar-facebook", nargs="?", const="", metavar="ARCHIVO",
                    help="conecta tu página de Facebook (token de Meta)")
    ap.add_argument("--agenda", action="store_true", help="planifica y enseña la agenda, sin publicar")
    ap.add_argument("--calendario", metavar="ARCHIVO", help="sustituye el calendario y replanifica")
    ap.add_argument("--una-vez", action="store_true", help="publica lo que toque y termina")
    ap.add_argument("--reintentar", action="store_true", help="reintenta ahora lo que dio error")
    ap.add_argument("--publicar-ahora", nargs=2, metavar=("CLIP", "RED"),
                    help="publica ya un clip en una red, sin esperar a su hora")
    args = ap.parse_args()

    if args.autorizar_youtube:
        return autorizar_youtube()
    if args.conectar_instagram is not None:
        return conectar_instagram(args.conectar_instagram or None)
    if args.conectar_threads is not None:
        return conectar_threads(args.conectar_threads or None)
    if args.conectar_facebook is not None:
        return conectar_facebook(args.conectar_facebook or None)
    if args.conectar_tiktok:
        return conectar_tiktok()
    cfg = cargar_config()
    ZoneInfo(cfg["zona_horaria"])  # falla pronto si falta tzdata

    with Cerrojo() as cerrojo:
        if args.calendario:
            cambiar_calendario(args.calendario)
            return ciclo(cfg, cerrojo, publicar=False)
        if args.publicar_ahora:
            publicar_ahora(cfg, args.publicar_ahora[0], normalizar(args.publicar_ahora[1]))
            return ciclo(cfg, cerrojo)
        if args.reintentar:
            reintentar(cfg)
            return ciclo(cfg, cerrojo)
        if args.agenda:
            return ciclo(cfg, cerrojo, publicar=False)
        if args.una_vez:
            return ciclo(cfg, cerrojo)
        log("Publicador en marcha. Deja clips en 'bandeja'. Ctrl+C para parar.")
        primera = True
        while True:
            ciclo(cfg, cerrojo, avisar=primera, mostrar=primera)
            primera = False
            for _ in range(60):
                time.sleep(1)
                cerrojo.refrescar()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nParado.")

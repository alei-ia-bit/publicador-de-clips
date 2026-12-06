#!/usr/bin/env python3
"""
Agente de clips: para cada vídeo que le pases crea título, descripción, hashtags y miniatura,
lo guarda todo en una carpeta "004_TÍTULO" y copia esa carpeta a la bandeja del publicador.

    python agente_clips.py                          # procesa los vídeos que haya en "entrada"
    python agente_clips.py "C:\\ruta\\video.mp4" ...  # procesa esos vídeos (el original no se mueve)
    python agente_clips.py vigilar                  # se queda mirando "entrada" y procesa lo que llegue
    python agente_clips.py miniatura 004 "TEXTO" [arriba|abajo]   # rehace la miniatura del clip 004
    python agente_clips.py comprobar                # mira que estén ffmpeg, la clave de Claude y la bandeja

Opciones: --sin-bandeja (no copia al publicador)   --bandeja RUTA (otra bandeja)
          --textos archivo.json (usa esos textos en vez de la IA)
"""

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps, ImageStat

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "config.json"
CONFIG_EJEMPLO = BASE / "config_ejemplo.json"
EXT_VIDEO = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv"}
INVALIDOS_WINDOWS = '<>:"/\\|?*'
NUMERO = re.compile(r"^(?:clip\s*)?(\d{3,})[_ ]", re.IGNORECASE)


class ErrorClip(Exception):
    pass


def log(msg):
    linea = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(linea, flush=True)
    try:
        (BASE / "registro.log").open("a", encoding="utf-8").write(linea + "\n")
    except OSError:
        pass


def cargar_config():
    if not CONFIG.exists():
        shutil.copy(CONFIG_EJEMPLO, CONFIG)
    with open(CONFIG, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg.setdefault("ia", {})
    cfg.setdefault("miniatura", {})
    return cfg


def ruta_cfg(cfg, clave, defecto):
    p = Path(cfg.get(clave) or defecto)
    return p if p.is_absolute() else BASE / p


# ============================================================== vídeo (ffmpeg)

def comprobar_ffmpeg():
    for exe in ("ffmpeg", "ffprobe"):
        if not shutil.which(exe):
            raise ErrorClip(f"No encuentro {exe}. Instálalo con: winget install Gyan.FFmpeg")


def info_video(video):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(video)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        duracion = float(json.loads(r.stdout)["format"]["duration"])
    except (KeyError, ValueError, json.JSONDecodeError):
        raise ErrorClip(f"No puedo leer el vídeo {video.name} (¿está dañado o a medio copiar?)")
    return duracion


def sacar_fotograma(video, segundo, destino, lado_max=None):
    filtro = ["-vf", f"scale='if(gt(iw,ih),{lado_max},-2)':'if(gt(iw,ih),-2,{lado_max})'"] if lado_max else []
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{max(0, segundo):.3f}", "-i", str(video),
                    "-frames:v", "1", "-q:v", "2", *filtro, str(destino)],
                   capture_output=True, check=False)
    if not destino.exists() or destino.stat().st_size == 0:
        raise ErrorClip(f"ffmpeg no pudo sacar el fotograma del segundo {segundo:.1f} de {video.name}")
    return destino


def momentos(duracion, n):
    """n instantes repartidos por el vídeo, evitando el primer y el último 4 %."""
    ini, fin = duracion * 0.04, duracion * 0.96
    if n == 1:
        return [duracion / 2]
    return [ini + (fin - ini) * i / (n - 1) for i in range(n)]


def nitidez(ruta):
    with Image.open(ruta) as im:
        bordes = im.convert("L").resize((360, int(360 * im.height / im.width))).filter(ImageFilter.FIND_EDGES)
        return ImageStat.Stat(bordes).var[0]


# ============================================================== textos (Claude)

ESQUEMA = {
    "type": "object",
    "properties": {
        "resumen": {"type": "string"},
        "titulo": {"type": "string"},
        "descripcion": {"type": "string"},
        "hashtags": {"type": "array", "items": {"type": "string"}},
        "etiquetas_youtube": {"type": "array", "items": {"type": "string"}},
        "texto_miniatura": {"type": "string"},
        "fotograma_miniatura": {"type": "integer"},
        "posicion_texto_miniatura": {"type": "string", "enum": ["arriba", "abajo"]},
    },
    "required": ["resumen", "titulo", "descripcion", "hashtags", "etiquetas_youtube",
                 "texto_miniatura", "fotograma_miniatura", "posicion_texto_miniatura"],
    "additionalProperties": False,
}


def prompt_sistema(cfg):
    ejemplos = "\n".join(f"- {t}" for t in cfg.get("titulos_ejemplo", []))
    return f"""Eres el editor de redes sociales de un canal de clips cortos.
Nicho del canal: {cfg.get('nicho', '')}
Público: {cfg.get('publico', '')}
Idioma: {cfg.get('idioma', 'español')}

Vas a ver varios fotogramas de UN clip, en orden, y datos del archivo. Primero entiende qué pasa
(quién hace qué, el momento clave, la reacción). Luego escribe los textos para publicarlo en
TikTok, YouTube Shorts, Instagram Reels, Facebook y Threads.

TÍTULO (máximo {cfg.get('max_caracteres_titulo', 90)} caracteres):
- 1 o 2 emojis relevantes al final.
- MAYÚSCULAS estratégicas (el estilo del canal es todo en mayúsculas).
- Una palabra de poder si encaja (IMPOSIBLE, LOCURA, NADIE ESPERABA, BRUTAL, ÉPICO, FATAL...).
- Que describa el momento concreto del clip y genere curiosidad, sin mentir sobre lo que se ve.
Títulos anteriores del canal (copia el estilo, no el contenido):
{ejemplos}

DESCRIPCIÓN (2-3 líneas, SIN hashtags y SIN repetir el título, porque el publicador ya pone el
título delante): cuenta el momento con gancho, incluye una llamada a la acción explícita
(sígueme / dale like / comparte) y termina con una pregunta para generar comentarios. 1-2 emojis.

HASHTAGS: entre 8 y 14 hashtags ESPECÍFICOS de este clip (lo que se ve: vehículo, lugar, acción,
personaje, emoción), con #, sin espacios ni tildes. No repitas estos, que ya se añaden siempre:
{' '.join(cfg.get('hashtags_fijos', []))}

ETIQUETAS_YOUTUBE: 10-15 palabras clave de búsqueda sin # (pueden tener espacios).

TEXTO_MINIATURA: 2 a 4 palabras MUY cortas en mayúsculas para poner gigante sobre la miniatura
(máximo 22 letras en total, sin emojis), que resuman el gancho. Ejemplos: "CAOS EN RUTA",
"¡SIN RUEDAS!", "NO LO VIO VENIR".
FOTOGRAMA_MINIATURA: el número (empezando en 1) del fotograma más llamativo y nítido para la
miniatura, idealmente el momento clave con acción o una cara de reacción.
POSICION_TEXTO_MINIATURA: "arriba" o "abajo": donde el texto gigante NO tape lo importante de ese
fotograma (la cara, el golpe, el vehículo). Si el fotograma ya trae un rótulo quemado arriba, mejor
"arriba" para taparlo, salvo que la acción esté justo ahí.
RESUMEN: una frase de lo que pasa en el clip (para el registro).
{cfg.get('reglas_extra', '')}"""


def generar_textos(cfg, fotogramas, nombre_archivo, duracion, vertical):
    clave = cfg["ia"].get("api_key") or os.environ.get("ANTHROPIC_API_KEY")
    if not clave:
        return None
    import anthropic
    contenido = []
    for i, f in enumerate(fotogramas, 1):
        contenido.append({"type": "text", "text": f"Fotograma {i}:"})
        contenido.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                      "data": base64.standard_b64encode(f.read_bytes()).decode()}})
    contenido.append({"type": "text", "text":
                      f"Datos del clip: archivo original \"{nombre_archivo}\" (el nombre puede dar pistas, o ser "
                      f"genérico), duración {duracion:.0f} s, formato {'vertical' if vertical else 'horizontal'}. "
                      "Escribe los textos."})
    cliente = anthropic.Anthropic(api_key=clave)
    try:
        resp = cliente.beta.messages.create(
            model=cfg["ia"].get("modelo", "claude-opus-5-5"),
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=prompt_sistema(cfg),
            output_config={"effort": cfg["ia"].get("esfuerzo", "medium"),
                           "format": {"type": "json_schema", "schema": ESQUEMA}},
            messages=[{"role": "user", "content": contenido}],
        )
    except anthropic.AuthenticationError:
        raise ErrorClip("La clave de Claude no es válida (config.json > ia > api_key)")
    except anthropic.RateLimitError:
        raise ErrorClip("Límite de uso de la API de Claude; lo reintento en la próxima pasada")
    except anthropic.APIStatusError as e:
        raise ErrorClip(f"Error {e.status_code} de la API de Claude: {e.message}")
    except anthropic.APIConnectionError:
        raise ErrorClip("Sin conexión con la API de Claude")
    if resp.stop_reason == "refusal":
        raise ErrorClip("Claude no ha querido describir este clip")
    if resp.stop_reason == "max_tokens":
        raise ErrorClip("La respuesta de Claude se cortó (max_tokens)")
    texto = next((b.text for b in resp.content if b.type == "text"), "")
    return json.loads(texto)


SIN_TILDES = str.maketrans("áéíóúüÁÉÍÓÚÜàèìòùÀÈÌÒÙ", "aeiouuAEIOUUaeiouAEIOU")


def limpiar_hashtag(h):
    h = h.strip().translate(SIN_TILDES)          # quita tildes pero conserva la ñ
    h = re.sub(r"[^\wñÑ]", "", h, flags=re.UNICODE)
    return f"#{h}" if h else ""


def recortar_titulo(titulo, maximo):
    """Recorta por palabras sin perder los emojis del final."""
    titulo = re.sub(r"\s+", " ", titulo).strip()
    if len(titulo) <= maximo:
        return titulo
    m = re.search(r"[\s\W]*$", titulo)
    cola = "".join(c for c in titulo[m.start():] if not c.isspace() and c not in "!?.,;:")
    cuerpo = titulo[:m.start()]
    sitio = maximo - len(cola) - 2
    cuerpo = cuerpo[:sitio].rsplit(" ", 1)[0].rstrip(" ,.;:-")
    if cuerpo.startswith("¡") and "!" not in cuerpo:
        cuerpo += "!"
    return f"{cuerpo} {cola}".strip()


def pulir_textos(cfg, t):
    """Aplica los límites aunque la IA (o tú) se pase."""
    titulo = recortar_titulo(t["titulo"], int(cfg.get("max_caracteres_titulo", 90)))
    vistos, hashtags = set(), []
    for h in list(cfg.get("hashtags_fijos", [])) + list(t.get("hashtags", [])):
        h = limpiar_hashtag(h)
        if h and h.lower() not in vistos:
            vistos.add(h.lower())
            hashtags.append(h)
    minimo = int(cfg.get("min_hashtags", 30))
    for h in cfg.get("hashtags_relleno", []):
        if len(hashtags) >= minimo:
            break
        h = limpiar_hashtag(h)
        if h and h.lower() not in vistos:
            vistos.add(h.lower())
            hashtags.append(h)
    descripcion = t["descripcion"].strip()
    descripcion = "\n".join(l for l in descripcion.splitlines() if not l.strip().startswith("#")).strip()
    etiquetas = [re.sub(r"[<>,#]", "", e).strip() for e in t.get("etiquetas_youtube", [])]
    etiquetas = [e for e in dict.fromkeys(etiquetas) if e]
    while sum(len(e) + 1 for e in etiquetas) > 480:   # YouTube admite ~500 caracteres de etiquetas
        etiquetas.pop()
    texto_min = re.sub(r"[^\w¡!¿? %$€\-]", "", t.get("texto_miniatura") or "", flags=re.UNICODE).strip().upper()
    return {**t, "titulo": titulo, "descripcion": descripcion, "hashtags": hashtags,
            "etiquetas_youtube": etiquetas, "texto_miniatura": texto_min or titulo.split(" ")[0]}


# ============================================================== miniatura

def fuente(cfg, tam):
    nombre = cfg["miniatura"].get("fuente", "impact.ttf")
    for candidato in (nombre, Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / nombre,
                      Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "ariblk.ttf"):
        try:
            return ImageFont.truetype(str(candidato), tam)
        except OSError:
            continue
    return ImageFont.load_default(tam)


def color(hexa):
    hexa = hexa.lstrip("#")
    return tuple(int(hexa[i:i + 2], 16) for i in (0, 2, 4))


def repartir_lineas(texto):
    palabras = texto.split()
    if len(texto) <= 9 or len(palabras) == 1:
        return [texto]
    mejor, diferencia = [texto], 10 ** 6
    for i in range(1, len(palabras)):
        a, b = " ".join(palabras[:i]), " ".join(palabras[i:])
        if abs(len(a) - len(b)) < diferencia:
            mejor, diferencia = [a, b], abs(len(a) - len(b))
    if len(palabras) >= 4 and max(len(l) for l in mejor) > 14:
        tercio = max(1, len(palabras) // 3)
        mejor = [" ".join(palabras[:tercio]), " ".join(palabras[tercio:2 * tercio]), " ".join(palabras[2 * tercio:])]
    return mejor


def componer_miniatura(cfg, fotograma, texto, destino, vertical, posicion=None):
    cm = cfg["miniatura"]
    W, H = (1080, 1920) if vertical else (1280, 720)
    with Image.open(fotograma) as im:
        base = ImageOps.fit(im.convert("RGB"), (W, H), Image.LANCZOS, centering=(0.5, 0.45))
    base = ImageEnhance.Contrast(base).enhance(1.12)
    base = ImageEnhance.Color(base).enhance(1.30)
    base = ImageEnhance.Sharpness(base).enhance(1.4)

    # viñeta y degradado oscuro abajo para que el texto se lea
    sombra = Image.new("L", (W, H), 0)
    d = ImageDraw.Draw(sombra)
    for i in range(60):
        d.rectangle([i * W // 240, i * H // 240, W - i * W // 240, H - i * H // 240], outline=int(120 - i * 2))
    sombra = sombra.filter(ImageFilter.GaussianBlur(W // 18))
    zona = int(H * (0.50 if vertical else 0.45))
    arriba_txt = (posicion or cm.get("posicion")) == "arriba"
    for y in range(zona, H):
        a = int(170 * ((y - zona) / (H - zona)) ** 1.3)
        fila = H - 1 - y if arriba_txt else y
        ImageDraw.Draw(sombra).line([(0, fila), (W, fila)], fill=max(a, sombra.getpixel((W // 2, fila))))
    base = Image.composite(Image.new("RGB", (W, H), (0, 0, 0)), base, sombra)

    # texto gigante: relleno degradado, contorno grueso, relieve 3D y sombra
    texto = texto.upper().strip()
    lineas = repartir_lineas(texto)
    ancho_max, alto_max = W * 0.88, H * (0.30 if vertical else 0.56)
    tam = int(W * (0.26 if vertical else 0.19))
    while tam > 30:
        f = fuente(cfg, tam)
        anchos = [f.getbbox(l, stroke_width=int(tam * 0.08))[2] for l in lineas]
        if max(anchos) <= ancho_max and tam * 1.02 * len(lineas) <= alto_max:
            break
        tam -= 4
    f = fuente(cfg, tam)
    grosor = max(4, int(tam * 0.075))
    relieve = max(3, int(tam * 0.07))
    interlineado = int(tam * 1.0)
    tam_capa = (W, int(interlineado * len(lineas) + grosor * 4 + relieve * 2))
    m_relleno, m_contorno = Image.new("L", tam_capa, 0), Image.new("L", tam_capa, 0)
    dr, dc = ImageDraw.Draw(m_relleno), ImageDraw.Draw(m_contorno)
    c1, c2 = color(cm.get("color_arriba", "#FFE600")), color(cm.get("color_abajo", "#FF7A00"))
    borde = color(cm.get("color_contorno", "#2A0700"))
    c3d = color(cm.get("color_relieve", "#8A1A00"))
    degradado = Image.new("RGBA", tam_capa, c2 + (255,))
    dg = ImageDraw.Draw(degradado)
    for i, linea in enumerate(lineas):
        x = (W - f.getbbox(linea, stroke_width=grosor)[2]) // 2 + grosor
        y = i * interlineado + grosor
        dc.text((x, y), linea, font=f, fill=255, stroke_width=grosor, stroke_fill=255)
        dr.text((x, y), linea, font=f, fill=255)
        _, arriba, _, abajo = f.getbbox(linea)
        for yy in range(y + arriba, y + abajo + 1):   # degradado de arriba a abajo de CADA línea
            k = (yy - y - arriba) / max(1, abajo - arriba)
            dg.line([(0, yy), (W, yy)], fill=tuple(int(c1[j] + (c2[j] - c1[j]) * k) for j in range(3)) + (255,))
    capa = Image.new("RGBA", tam_capa, (0, 0, 0, 0))
    for k in range(relieve, 0, -1):   # relieve 3D hacia abajo
        capa.paste(Image.new("RGBA", tam_capa, c3d + (255,)), (0, k), m_contorno)
    capa.paste(Image.new("RGBA", tam_capa, borde + (255,)), (0, 0), m_contorno)
    capa.paste(degradado, (0, 0), m_relleno)
    angulo = float(cm.get("inclinacion", -3))
    capa = capa.rotate(angulo, resample=Image.BICUBIC, expand=True)
    sombra_txt = Image.new("RGBA", capa.size, (0, 0, 0, 0))
    sombra_txt.paste((0, 0, 0, 210), (0, 0), capa.split()[3])
    sombra_txt = sombra_txt.filter(ImageFilter.GaussianBlur(grosor * 1.5))
    arriba_del_todo = (posicion or cm.get("posicion")) == "arriba"
    centro_y = int(H * ((0.21 if vertical else 0.25) if arriba_del_todo else (0.75 if vertical else 0.70)))
    pos = ((W - capa.width) // 2, max(0, min(H - capa.height, centro_y - capa.height // 2)))
    lienzo = base.convert("RGBA")
    lienzo.alpha_composite(sombra_txt, (pos[0] + grosor, min(H - capa.height, pos[1] + grosor * 2)))
    lienzo.alpha_composite(capa, pos)

    logo = cm.get("logo")
    if logo and Path(logo).exists():
        with Image.open(logo) as lg:
            lg = lg.convert("RGBA")
            ancho = int(W * 0.22)
            lg = lg.resize((ancho, int(lg.height * ancho / lg.width)), Image.LANCZOS)
            lienzo.alpha_composite(lg, (int(W * 0.04), int(H * 0.03)))

    final = lienzo.convert("RGB")
    for calidad in (92, 85, 78, 70):   # YouTube no acepta miniaturas de más de 2 MB
        final.save(destino, "JPEG", quality=calidad, optimize=True)
        if destino.stat().st_size < 1_900_000:
            break
    return destino


# ============================================================== carpetas

def nombre_seguro(texto, maximo=110):
    t = "".join(c for c in texto if c not in INVALIDOS_WINDOWS and ord(c) >= 32)
    t = re.sub(r"\s+", " ", t).strip().rstrip(". ")
    if len(t) > maximo:
        t = t[:maximo].rsplit(" ", 1)[0].rstrip(". ")
    return t or "clip"


def siguiente_numero(cfg, carpetas):
    maximo = int(cfg.get("numero_inicial", 1)) - 1
    for c in carpetas:
        if c and c.exists():
            for p in c.iterdir():
                m = NUMERO.match(p.name)
                if p.is_dir() and m:
                    maximo = max(maximo, int(m.group(1)))
    return maximo + 1


def copiar_a_bandeja(carpeta, bandeja):
    """Copia la carpeta del clip a la bandeja dejando titulo.txt para el final: el publicador
    ignora una carpeta sin titulo.txt, así nunca coge un clip a medio copiar."""
    destino = bandeja / carpeta.name
    if destino.exists():
        raise ErrorClip(f"Ya existe {destino}; no lo piso")
    destino.mkdir(parents=True)
    ultimos = []
    for p in sorted(carpeta.iterdir()):
        if p.is_file():
            if p.name.lower() == "titulo.txt":
                ultimos.append(p)
            elif not p.name.startswith("."):
                shutil.copy2(p, destino / p.name)
    for p in ultimos:
        shutil.copy2(p, destino / p.name)
    return destino


# ============================================================== proceso de un vídeo

def procesar(cfg, video, bandeja, textos_dados=None, mover_original=False):
    comprobar_ffmpeg()
    video = Path(video)
    log(f"Procesando {video.name}")
    duracion = info_video(video)
    clips = ruta_cfg(cfg, "carpeta_clips", "clips")
    clips.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="clip_") as tmp:
        tmp = Path(tmp)
        n = int(cfg.get("fotogramas_ia", 8))
        instantes = momentos(duracion, n)
        fotos = [sacar_fotograma(video, s, tmp / f"f{i + 1:02d}.jpg", lado_max=1024) for i, s in enumerate(instantes)]
        vertical = Image.open(fotos[0]).height >= Image.open(fotos[0]).width

        if textos_dados is not None:
            t = textos_dados
            origen = "textos dados a mano"
        else:
            t = generar_textos(cfg, fotos, video.name, duracion, vertical)
            origen = f"IA ({cfg['ia'].get('modelo', 'claude-opus-5-5')})"
            if t is None:
                return dejar_pendiente(cfg, video, fotos, duracion, vertical)
        t = pulir_textos(cfg, t)

        # fotograma de la miniatura: el elegido, a resolución completa y el más nítido de su entorno
        idx = min(max(int(t.get("fotograma_miniatura") or (n // 2)), 1), n) - 1
        candidatos = []
        for k, desfase in enumerate((-0.12, 0.0, 0.12)):
            s = min(max(instantes[idx] + desfase, 0), max(duracion - 0.1, 0))
            try:
                candidatos.append(sacar_fotograma(video, s, tmp / f"m{k}.jpg"))
            except ErrorClip:
                pass
        mejor = max(candidatos, key=nitidez) if candidatos else fotos[idx]

        num = siguiente_numero(cfg, [clips, bandeja, bandeja.parent / "publicados" if bandeja else None])
        formato = cfg.get("formato_carpeta", "{num}_{titulo}")
        nombre = nombre_seguro(formato.format(num=f"{num:03d}", titulo=t["titulo"]))
        carpeta = clips / nombre
        carpeta.mkdir()
        componer_miniatura(cfg, mejor, t["texto_miniatura"], carpeta / "miniatura.jpg", vertical,
                           t.get("posicion_texto_miniatura"))
        shutil.copy2(video, carpeta / f"video{video.suffix.lower()}")
        escribir_textos(carpeta, t)
        (carpeta / "info.json").write_text(json.dumps({
            "original": str(video), "creado": datetime.now().isoformat(timespec="seconds"),
            "duracion_s": round(duracion, 1), "vertical": vertical, "origen_textos": origen,
            "resumen": t.get("resumen", ""), "texto_miniatura": t["texto_miniatura"],
            "posicion_texto_miniatura": t.get("posicion_texto_miniatura", ""),
            "fotograma_miniatura": idx + 1, "segundo_miniatura": round(instantes[idx], 2)}, ensure_ascii=False, indent=2), encoding="utf-8")

    log(f"  -> {carpeta.name}")
    if bandeja and cfg.get("copiar_a_bandeja", True):
        destino = copiar_a_bandeja(carpeta, bandeja)
        log(f"  -> copiado al publicador: {destino}")
    if mover_original:
        hechos = video.parent / "procesados"
        hechos.mkdir(exist_ok=True)
        shutil.move(str(video), str(hechos / video.name))
    return carpeta


def escribir_textos(carpeta, t):
    hashtags = " ".join(t["hashtags"])
    (carpeta / "titulo.txt").write_text(t["titulo"] + "\n", encoding="utf-8")
    (carpeta / "descripcion.txt").write_text(f"{t['descripcion']}\n\n{hashtags}\n", encoding="utf-8")
    (carpeta / "hashtags.txt").write_text(hashtags + "\n", encoding="utf-8")
    (carpeta / "etiquetas.txt").write_text(", ".join(t["etiquetas_youtube"]) + "\n", encoding="utf-8")


def dejar_pendiente(cfg, video, fotos, duracion, vertical):
    """Sin clave de Claude: deja fotogramas + prompt para que los pegues en cualquier IA."""
    pend = ruta_cfg(cfg, "carpeta_pendientes", "pendientes") / nombre_seguro(video.stem, 80)
    (pend / "fotogramas").mkdir(parents=True, exist_ok=True)
    for f in fotos:
        shutil.copy2(f, pend / "fotogramas" / f.name)
    (pend / "video_original.txt").write_text(str(video), encoding="utf-8")
    (pend / "PROMPT.txt").write_text(
        prompt_sistema(cfg) + f"\n\nArchivo: {video.name}, {duracion:.0f} s, "
        f"{'vertical' if vertical else 'horizontal'}. Te adjunto {len(fotos)} fotogramas en orden.\n\n"
        "Responde SOLO con un JSON con estas claves: resumen, titulo, descripcion, hashtags (lista), "
        "etiquetas_youtube (lista), texto_miniatura, fotograma_miniatura (número), "
        "posicion_texto_miniatura (arriba/abajo).", encoding="utf-8")
    log(f"  Sin clave de IA: he dejado fotogramas y PROMPT.txt en {pend}. Pega el prompt y las fotos en "
        "una IA, guarda su respuesta como textos.json en esa carpeta y vuelve a ejecutar el agente.")
    return None


def completar_pendientes(cfg, bandeja):
    pendientes = ruta_cfg(cfg, "carpeta_pendientes", "pendientes")
    hechos = 0
    if not pendientes.exists():
        return 0
    for p in sorted(pendientes.iterdir()):
        textos = p / "textos.json"
        if not (p.is_dir() and textos.exists()):
            continue
        video = Path((p / "video_original.txt").read_text(encoding="utf-8").strip())
        if not video.exists():
            log(f"Pendiente {p.name}: no encuentro el vídeo {video}")
            continue
        try:
            t = json.loads(re.search(r"\{.*\}", textos.read_text(encoding="utf-8"), re.S).group(0))
        except (AttributeError, json.JSONDecodeError):
            log(f"Pendiente {p.name}: textos.json no es un JSON válido")
            continue
        entrada = ruta_cfg(cfg, "carpeta_entrada", "entrada")
        if procesar(cfg, video, bandeja, textos_dados=t, mover_original=video.parent == entrada):
            shutil.rmtree(p)
            hechos += 1
    return hechos


# ============================================================== comandos

def videos_en(carpeta, estable_s=20):
    if not carpeta.exists():
        carpeta.mkdir(parents=True)
        return []
    ahora = time.time()
    return [p for p in sorted(carpeta.iterdir())
            if p.is_file() and p.suffix.lower() in EXT_VIDEO and ahora - p.stat().st_mtime > estable_s]


def pasada(cfg, bandeja):
    entrada = ruta_cfg(cfg, "carpeta_entrada", "entrada")
    pendientes = ruta_cfg(cfg, "carpeta_pendientes", "pendientes")
    ya_pendientes = {(p / "video_original.txt").read_text(encoding="utf-8").strip()
                     for p in pendientes.glob("*") if (p / "video_original.txt").exists()} if pendientes.exists() else set()
    hechos = 0
    for v in videos_en(entrada):
        if str(v) in ya_pendientes:
            continue
        try:
            if procesar(cfg, v, bandeja, mover_original=cfg.get("mover_originales", True)):
                hechos += 1
        except ErrorClip as e:
            log(f"  ERROR con {v.name}: {e}")
    hechos += completar_pendientes(cfg, bandeja)
    return hechos


def rehacer_miniatura(cfg, num, texto, bandeja, posicion=None):
    clips = ruta_cfg(cfg, "carpeta_clips", "clips")
    carpeta = next((p for p in clips.iterdir() if p.is_dir() and NUMERO.match(p.name)
                    and int(NUMERO.match(p.name).group(1)) == int(num)), None)
    if not carpeta:
        raise ErrorClip(f"No encuentro el clip {num} en {clips}")
    info = json.loads((carpeta / "info.json").read_text(encoding="utf-8"))
    video = next(p for p in carpeta.iterdir() if p.stem == "video")
    duracion = info_video(video)
    with tempfile.TemporaryDirectory() as tmp:
        instantes = momentos(duracion, int(cfg.get("fotogramas_ia", 8)))
        foto = sacar_fotograma(video, instantes[int(info.get("fotograma_miniatura", 4)) - 1], Path(tmp) / "m.jpg")
        componer_miniatura(cfg, foto, texto, carpeta / "miniatura.jpg", info.get("vertical", True),
                           posicion or info.get("posicion_texto_miniatura"))
        if posicion:
            info["posicion_texto_miniatura"] = posicion
    info["texto_miniatura"] = texto.upper()
    (carpeta / "info.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"Miniatura de {carpeta.name} rehecha con '{texto.upper()}'")
    if bandeja and (bandeja / carpeta.name).exists():
        shutil.copy2(carpeta / "miniatura.jpg", bandeja / carpeta.name / "miniatura.jpg")
        log("  (también actualizada en la bandeja del publicador)")


class Cerrojo:
    """Evita que dos ejecuciones (la tarea programada y tú a mano) cojan el mismo vídeo."""
    RUTA = BASE / ".agente_clips.lock"

    def __enter__(self):
        if self.RUTA.exists() and time.time() - self.RUTA.stat().st_mtime < 60 * 60:
            raise ErrorClip("Ya hay otra ejecución del agente de clips trabajando (.agente_clips.lock). "
                            "Si no es así, borra ese archivo.")
        self.RUTA.write_text(str(os.getpid()))
        return self

    def __exit__(self, *exc):
        self.RUTA.unlink(missing_ok=True)


def main():
    ap = argparse.ArgumentParser(description="Agente de clips: textos + miniatura -> bandeja del publicador")
    ap.add_argument("cosas", nargs="*", help="vídeos, o: vigilar | miniatura NUM TEXTO | comprobar")
    ap.add_argument("--sin-bandeja", action="store_true")
    ap.add_argument("--bandeja")
    ap.add_argument("--textos", help="JSON con titulo, descripcion, hashtags... (en vez de la IA)")
    ap.add_argument("--sin-ia", action="store_true",
                    help="no llamar a la API de Claude aunque haya clave: deja los clips en pendientes/ "
                         "(lo usa la tarea programada de la app de Claude, que escribe ella los textos)")
    args = ap.parse_args()
    cfg = cargar_config()
    if args.sin_ia:
        cfg.setdefault("ia", {})["api_key"] = ""
        os.environ.pop("ANTHROPIC_API_KEY", None)
    bandeja = None if args.sin_bandeja else Path(args.bandeja or cfg.get("bandeja_publicador", ""))
    if bandeja and not bandeja.exists():
        sys.exit(f"No existe la bandeja del publicador: {bandeja}")
    try:
        if args.cosas[:1] == ["comprobar"]:
            comprobar_ffmpeg()
            print("ffmpeg: OK")
            print(f"Bandeja: {bandeja} {'(OK)' if bandeja and bandeja.exists() else '(NO EXISTE)'}")
            clave = cfg['ia'].get('api_key') or os.environ.get('ANTHROPIC_API_KEY')
            print(f"Clave de Claude: {'sí' if clave else 'NO (los clips quedarán en pendientes/ con un PROMPT.txt)'}")
            print(f"Siguiente número de clip: {siguiente_numero(cfg, [ruta_cfg(cfg, 'carpeta_clips', 'clips'), bandeja, bandeja.parent / 'publicados' if bandeja else None]):03d}")
        elif args.cosas[:1] == ["miniatura"]:
            if len(args.cosas) < 3:
                sys.exit('Uso: python agente_clips.py miniatura 004 "TEXTO NUEVO"')
            resto = args.cosas[2:]
            posicion = resto.pop() if resto and resto[-1].lower() in ("arriba", "abajo") else None
            rehacer_miniatura(cfg, args.cosas[1], " ".join(resto), bandeja, posicion and posicion.lower())
        elif args.cosas[:1] == ["vigilar"]:
            log(f"Vigilando {ruta_cfg(cfg, 'carpeta_entrada', 'entrada')} (Ctrl+C para parar)")
            while True:
                try:
                    with Cerrojo():
                        pasada(cfg, bandeja)
                except ErrorClip as e:
                    log(str(e))
                time.sleep(30)
                cfg = cargar_config()
        elif args.cosas:
            textos = json.loads(Path(args.textos).read_text(encoding="utf-8")) if args.textos else None
            for v in args.cosas:
                if not Path(v).exists():
                    log(f"No existe: {v}")
                    continue
                procesar(cfg, Path(v), bandeja, textos_dados=textos)
        else:
            with Cerrojo():
                n = pasada(cfg, bandeja)
            log(f"Hecho: {n} clip(s) nuevos.")
    except ErrorClip as e:
        log(f"ERROR: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        log("Parado.")


if __name__ == "__main__":
    main()

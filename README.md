# Publicador de clips

> **English:** a free, local tool for short-video creators. Drop a clip in a folder: Claude watches it and
> writes the title, description, hashtags and YouTube tags, a thumbnail is generated, and the clip is
> scheduled and published on YouTube, Instagram Reels, Facebook, Threads and TikTok through their official
> APIs. Runs on your own PC with Python. Docs are in Spanish.

Dos programas que trabajan juntos:

1. **`agente_clips/`**: le pasas un vídeo y prepara todo lo que hace falta para publicarlo: título,
   descripción, hashtags, etiquetas de YouTube y miniatura.
2. **`publicador/`**: coge esos clips, los reparte en tu calendario semanal y los publica a su hora en
   cada red.

```
vídeo → agente_clips → publicador/bandeja → YouTube · Instagram · Facebook · Threads · TikTok
```

Pensado para Windows (trae `.bat` y `.ps1`), pero el código es Python y funciona en cualquier sistema.

## Requisitos

- Python 3.10 o superior
- [ffmpeg](https://ffmpeg.org) (en Windows: `winget install Gyan.FFmpeg`)
- Opcional: una clave de la [API de Claude](https://platform.claude.com) para que el agente escriba los textos solo

```
pip install -r agente_clips/requirements.txt -r publicador/requirements.txt
```

---

## 1. Agente de clips

Para cada vídeo:

1. Saca 8 fotogramas repartidos por el clip y se los enseña a Claude (con visión), junto con el nombre
   del archivo y las reglas de tu canal.
2. Claude escribe **título**, **descripción** con llamada a la acción, **hashtags** (tus fijos más los
   específicos del clip) y **etiquetas de YouTube**, y elige el mejor fotograma para la miniatura.
3. Crea la **miniatura** (1080×1920 si el vídeo es vertical, 1280×720 si es horizontal) con texto grande,
   colocado donde no tape la acción.
4. Lo guarda todo en `clips/NNN_TÍTULO/` y copia esa carpeta a la bandeja del publicador
   (`titulo.txt` va el último, para que el publicador nunca coja una carpeta a medias).

**Cómo pasarle vídeos:**
- Arrastra uno o varios vídeos encima de `procesar_videos.bat`, o déjalos en `entrada/` y haz doble clic.
- `vigilar.bat` revisa `entrada/` cada 30 segundos; `instalar_tarea_programada.ps1` hace que Windows lo
  revise cada 5 minutos, sin ventanas.
- `instalar_menu_enviar_a.ps1` añade *clic derecho en un vídeo → Enviar a → Agente de clips*.

**Sin clave de Claude** también funciona: deja en `pendientes/<vídeo>/` los fotogramas y un `PROMPT.txt`.
Pégalos en cualquier IA, guarda su respuesta como `textos.json` en esa carpeta y vuelve a ejecutar el
agente: hace la miniatura y la copia a la bandeja.

**Comandos:**
```
python agente_clips.py                          # procesa lo que haya en entrada/
python agente_clips.py video.mp4 ...            # procesa esos vídeos
python agente_clips.py comprobar                # mira ffmpeg, la clave y la bandeja
python agente_clips.py miniatura 004 "NO LO VIO VENIR" abajo   # rehace una miniatura
```
Opciones: `--textos archivo.json` (tus textos en vez de la IA), `--sin-ia`, `--sin-bandeja`, `--bandeja RUTA`.

**Ajustes:** la primera vez se crea `config.json` a partir de `config_ejemplo.json` (viene configurado para
un canal de clips de GTA como ejemplo). Cambia `nicho`, `publico`, `titulos_ejemplo`, `hashtags_fijos` y
`reglas_extra` para tu canal, y pon tu clave en `ia.api_key` (o en la variable `ANTHROPIC_API_KEY`).
`miniatura` controla fuente, colores, inclinación y un logo opcional.

---

## 2. Publicador

Deja un clip en `publicador/bandeja/` (una carpeta por clip) y el publicador:
1. Lo asigna al **siguiente hueco libre de cada red** según `calendario.csv`.
2. Adapta el texto a cada plataforma (límites de caracteres, símbolos no admitidos).
3. Lo publica a su hora y, cuando termina en todas las redes, lo mueve a `publicados/`.

| Archivo del clip | ¿Obligatorio? | Para qué |
|---|---|---|
| `video.mp4` (o .mov…) | Sí | El vídeo |
| `titulo.txt` | Sí | El título |
| `descripcion.txt` | No | La descripción |
| `miniatura.jpg` / `.png` | No | Miniatura (YouTube y Facebook) |
| `etiquetas.txt` | No | Etiquetas de YouTube, separadas por comas |
| `redes.txt` | No | Solo estas redes (una por línea) |
| `titulo_youtube.txt`, `descripcion_tiktok.txt`… | No | Texto distinto para una red |

**Calendario** (`calendario.csv`, copia `calendario_ejemplo.csv`): columnas `dia;hora;red` y, opcional,
`zona`. `dia` acepta `lunes`…`domingo`, `todos`, `laborables`, `finde` o rangos como `lunes-jueves`.
Si cambias el calendario, lo pendiente se vuelve a repartir solo.

**Redes:**
| Red | Cómo | Conectar |
|---|---|---|
| YouTube | API de YouTube Data, con miniatura; puede dejarlo programado en YouTube | `client_secret.json` de Google Cloud y `--autorizar-youtube` |
| Instagram (Reels) | API de Instagram, subida directa desde el PC | token de Meta y `--conectar-instagram` |
| Facebook (página) | API de vídeos de páginas | token de Meta y `--conectar-facebook` |
| Threads | API de Threads; toma el vídeo del Reel ya publicado en Instagram | token de Threads y `--conectar-threads` |
| TikTok | Content Posting API | tu app de TikTok y `--conectar-tiktok` |

La red que no esté conectada sale en `agenda.csv` como `manual`, con su hora y el texto listo para pegar.
Para Instagram, Threads y TikTok el vídeo se convierte con ffmpeg al formato que piden (H.264/AAC).

Cada red exige tu propia app de desarrollador. TikTok solo deja publicar en privado a las apps que no ha
auditado, y YouTube solo acepta miniaturas personalizadas en canales verificados por teléfono.

**Comandos:**
```
python publicador.py --agenda               # planifica y enseña la agenda, sin publicar
python publicador.py --una-vez              # publica lo que toque ahora y termina
python publicador.py                        # se queda en marcha y publica a su hora
python publicador.py --reintentar           # reintenta lo que dio error
python publicador.py --publicar-ahora CLIP RED
python publicador.py --calendario nuevo.csv
```
Para no dejar una ventana abierta, programa `python publicador.py --una-vez` cada 5 minutos en el
Programador de tareas.

Si el PC estaba apagado a la hora de una publicación y pasan más de `tolerancia_minutos`, se mueve sola
al siguiente hueco libre.

**Ajustes** (`config.json`, copia `config_ejemplo.json`): `zona_horaria`, `tolerancia_minutos` y, por red,
`youtube` (`categoria`, `privacidad`, `para_ninos`, `subir_por_adelantado`), `instagram`
(`compartir_en_feed`, `portada_segundo`) y `tiktok` (`privacidad`, `portada_segundo`).

---

## Seguridad

`config.json`, `client_secret.json` y los `token_*.json` dan acceso a tus cuentas. Están en `.gitignore`:
no los subas ni los compartas.

Este proyecto no está afiliado a YouTube, Meta, TikTok ni Anthropic.

## Licencia

[MIT](LICENSE)

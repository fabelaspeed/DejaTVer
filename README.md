# dejaTVer

Buscador propio para buscar videos, música, películas y series en donde
sea y descargarlos: MP3, MP4 y MKV, en la mejor calidad, con subtítulos.

- Sin cuentas, sin códigos, sin límites.
- Sin trailers: solo películas completas o capítulos completos.
- Modo pegar-enlace estilo SaveFrom: YouTube, Instagram, Facebook, TikTok.
- Club-HD como fuente de MKV para películas y series.
- Búsqueda en YouTube con yt-dlp y respaldo web verificado.

## Despliegue

- **Render (gratis):** `render.yaml` crea el servicio web Docker, plan
  free. Render pone el puerto en la variable `PORT` y el servidor lo lee
  de ahí. Salud en `/health`.
- **Oracle Always Free:** ver `DESPLIEGUE-ORACLE.md` en el proyecto local.
- **Hugging Face:** los Spaces Docker necesitan PRO ($9/mes); no es gratis.

## Nota sobre el logo

`frontend/index.html` lleva el logo v11 (colibrí con lupa) incrustado en
base64 porque el conector de GitHub no sube archivos binarios. El logo es
el mismo aprobado, solo cambia cómo va guardado. El `frontend/` local
sigue usando `logo.png` aparte.

## Límites

- Netflix, Prime Video, Disney+ y HBO Max no se pueden descargar por el
  DRM: dejaTVer busca la copia abierta en otro lado y esa sí la baja.
- Instagram/Facebook solo si el post es público.

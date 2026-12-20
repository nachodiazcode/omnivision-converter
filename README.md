# OmniVision Converter API

Backend de conversión para [OmniVision](https://omnivision-yt-converter.netlify.app/).
Convierte videos de YouTube a:

- **Apple Music `.m4a` (AAC 256 kbps)** con carátula cuadrada en HD (`covr`), título/artista limpios y letra incrustada (`©lyr`).
- **MP3 Ultra (320 kbps)** con etiquetas ID3v2.3, carátula y letra (`USLT`).
- **MP4 Ultra (hasta 1080p)** remux sin recodificación pesada.

Incluye `yt-dlp`, `FFmpeg`, `Deno` y `bgutil-ytdlp-pot-provider` en un único contenedor Docker listo para Render (Free tier).

## Endpoints

- `GET /health` — estado del servicio y herramientas (`ffmpeg`, `yt-dlp`, `deno`, `pot_provider`).
- `POST /api/convert` — inicia una conversión en segundo plano (`url`, `format_type`, `custom_title`, `custom_artist`, `custom_lyrics`).
- `GET /api/status/{job_id}` — estado de la tarea (`processing`, `completed`, `failed`).
- `GET /api/download/{filename}` — descarga el archivo generado.

## Variables de entorno opcionales

- `YOUTUBE_COOKIES_B64`: archivo `cookies.txt` (formato Netscape) codificado en Base64, solo si YouTube solicita verificación anti-bot en la IP del servidor.

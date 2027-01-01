# airbnb_explorer

Seguimiento diario del calendario público de anuncios de Airbnb para inferir **reservas, anticipación de reserva y ocupación real** durante un periodo corto de observación.

Proyecto personal y educativo. Nació para contrastar las estimaciones de ocupación de [Inside Airbnb](https://insideairbnb.com/), que se basan en reseñas y cortes trimestrales, con lo que se observa día a día en unos pocos anuncios.

## Cómo funciona

1. **Captura** (`capture`): una vez al día abre cada anuncio en un navegador controlado por [Playwright](https://playwright.dev/python/), copia la respuesta del calendario que el propio sitio carga y la guarda.
   Además abre cada anuncio **con fechas** (2 adultos, una estadía libre a 12–20 días, alternando fin de semana y entre semana) y guarda la cotización que muestra la página en `data/prices.csv`. El precio es el total que paga el huésped, con tarifas incluidas; el anfitrión recibe menos.
2. **Comparación** (`analyze`): compara cada captura con la anterior. Una noche futura que pasa de *libre* a *no disponible* es una reserva probable. Una que pasa de *no disponible* a *libre* es una cancelación o un desbloqueo.
3. **Visor** (`viewer/index.html`): cuatro pestañas. Las dos primeras:
   - **Resumen por zona:** métricas por periodo (7, 14, 30 días o todo), mapa de los próximos 30 días por anuncio, tendencia de noches no disponibles, anticipación de reserva, tabla de anuncios y salud de la captura (con aviso cuando la última corrida falla).
   - **Detalle por anuncio:** ventana móvil con las próximas 30 o 60 noches desde la última captura × las últimas 7, 14 o 30 capturas; las capturas fallidas se ven como columnas rayadas.

### Limitaciones

- "No disponible" mezcla reservas y bloqueos del anfitrión. Por eso el método se fija en los **cambios** de un día a otro, no en el estado.
- Dos reservas contiguas detectadas el mismo día se cuentan como una sola estancia.
- **Aviso previo:** si un anfitrión exige reservar con anticipación, Airbnb marca como no disponible la noche de hoy (o de mañana) en cada captura. El visor y `analyze` lo detectan (cuando pasa en el 60% de los días o más) y no cuentan esas noches como ocupación ni como reserva; el anuncio aparece con `*`.
- **Perfil del huésped (reseñas):** `python3 -m explorer reviews` lee las reseñas públicas y guarda solo datos derivados en `data/reviews.csv`: fecha, idioma, origen (Bogotá, resto de Colombia o exterior), país si es del exterior, y el dato destacado de Airbnb (duración o tipo de viaje). Nunca nombres, fotos, ciudades ni usuarios. Las reseñas se leen ordenadas por "Más recientes" (no por relevancia, que favorece las del idioma de quien mira) y se baja en la lista hasta cubrir 6 meses. Cada reseña trae un solo dato destacado, así que el tipo de viaje es un mínimo. Solo aparecen los huéspedes que dejan reseña.
- **Anuncios inactivos:** los que no tienen ninguna reserva detectada en todo su historial, con al menos 21 días observados. Siguen en las capturas, pero la ocupación de activos, el ingreso, la demanda, el precio y la rentabilidad se calculan sin ellos; la matriz también muestra la ocupación de todos. Un anuncio con una sola reserva cuenta como activo.
- **Ingreso bruto de los últimos 30 días** (pestaña principal): precio mediano de los últimos 30 días × noches ocupadas en las últimas 30 noches, lo que pagaron los huéspedes con tarifas. No depende del selector de periodo. Si al anuncio le faltan noches por observar (captura fallida, aviso previo o anuncio nuevo), se lleva a 30 noches y se marca con "≈". Las pestañas de Precios y Rentabilidad proyectan el ingreso mensual con la ocupación del periodo elegido.
- **Estancias largas y bloqueos:** el calendario no distingue una estancia de un mes de un bloqueo del anfitrión. Un bloque de 14 noches o más tomado de una vez (o ya bloqueado así en la primera captura) queda *fuera de mercado*: no cuenta como reserva, y sus noches salen de la ocupación y del ingreso, porque no son renta corta. Una reserva corta que cae entera dentro de ese bloque se trata como parte de él. Un anuncio con el 70% o más de las últimas 30 noches fuera de mercado se trata como inactivo.
- **Demanda por mes** (pestaña principal): ocupación, precio por noche o ingreso bruto de cada zona por mes, con las noches ya pasadas de los anuncios activos sumadas. El mes en curso aparece desde su día 7. Las reseñas y el perfil del huésped sí incluyen los anuncios fuera de mercado.
- **Detalle por anuncio:** las flechas ◀ ▶ mueven las noches mostradas, desde la primera captura de la ventana hasta donde llega el calendario; "Hoy" vuelve al inicio.
- En las pestañas de precios y rentabilidad, un anuncio entra en el cálculo de ingreso solo con 7 o más noches observadas en el periodo, y se excluyen los precios atípicos (más de 3 veces o menos de un tercio de la mediana de su zona). Las cotizaciones "por mes" o "por semana" se guardan con estado `not_nightly` y no se usan como precio por noche.
- Con pocos anuncios y dos semanas, los resultados sirven para entender el comportamiento, no para estimar la ocupación de una zona.

## Estructura

```
airbnb_explorer/
├── explorer/               Código (paquete de Python)
│   ├── __main__.py         Línea de comandos (capture, analyze, audit, export-viewer, publish)
│   ├── config.py           Rutas y lectura de listings.json
│   ├── scraper.py          Navegador y captura del calendario
│   ├── parser.py           Respuesta de Airbnb → registros
│   ├── capture.py          Captura diaria de todos los anuncios
│   ├── storage.py          Archivos CSV y registro
│   ├── analysis.py         Detección de reservas y métricas
│   ├── audit.py            Revisión de anuncios inactivos o bloqueados
│   ├── viewer_data.py      Genera viewer/data.js
│   ├── notify.py           Notificaciones por ntfy
│   └── publish.py          Publicación del visor en GitHub Pages
├── viewer/index.html       Visor (se abre en cualquier navegador)
├── scheduling/             Programación diaria en macOS (launchd)
├── listings.example.json   Plantilla de anuncios
└── requirements.txt
```

Se generan localmente y **no se suben al repositorio**: `listings.json`, `settings.json`, `assumptions.json`, `data/` y `viewer/data.js`.

## Instalación (macOS)

Requiere Python 3.9 o superior.

```bash
git clone https://github.com/fjmartinez0/airbnb_explorer.git
cd airbnb_explorer
pip3 install -r requirements.txt
python3 -m playwright install chromium
cp listings.example.json listings.json
```

Edita `listings.json` con tus anuncios:

```json
{"label": "lago-1", "id": "1450910272391543816", "zone": "El Lago", "host": ""}
```

- `id`: el número de `airbnb.com/rooms/<ID>`.
- `zone`: texto libre. Los anuncios con la misma zona se agrupan en el resumen.
- `host`: opcional. Si lo dejas vacío, se usa el nombre del anfitrión que aparece en el anuncio.

Para dejar de seguir un anuncio, bórralo de `listings.json`: su historial se conserva en `data/`, pero sale del visor y de las capturas.

### Ajustes y notificaciones

```bash
cp settings.example.json settings.json
```

| Ajuste | Para qué |
|---|---|
| `ntfy_topic` | Canal de [ntfy](https://ntfy.sh) que recibe el resumen diario. Vacío = sin notificaciones. |
| `start_delay_minutes` | Espera aleatoria opcional antes de una corrida programada (por defecto 0: sin espera). |
| `pause_between_listings_seconds` | Pausa aleatoria entre anuncios (por defecto 60 a 300 s: de 1 a 5 min). |
| `retry_failed` | Reintenta una vez el anuncio que falle. |
| `quote_enabled` | Abre los anuncios con fechas para guardar la cotización (por defecto sí). |
| `quote_lead_days` | Rango de llegada de la estadía cotizada, en días desde hoy (por defecto 12 a 20). |
| `publish_github_pages` | Publica el visor en la rama `gh-pages` después de cada captura. |
| `public_url` | Dirección del visor publicado; la notificación la abre al tocarla. |
| `public_include_identifiers` | Incluye nombres de anfitriones e IDs en la copia pública (por defecto no). |
| `reviews_max` | Máximo de reseñas por anuncio en cada lectura, las más recientes (por defecto 100). |
| `reviews_weekday` | Día de la semana para leer también las reseñas (0 = lunes … 6 = domingo; vacío = nunca). Solo se guardan datos agregados. |

Los canales del servidor público de ntfy son abiertos: cualquiera que conozca el nombre puede leerlos. Por eso la notificación solo incluye etiquetas, estados y conteos.

## Uso

```bash
python3 -m explorer capture --visible   # primera prueba, mostrando el navegador
python3 -m explorer capture             # captura normal
python3 -m explorer capture --only lago-1
python3 -m explorer analyze             # resultados en data/analysis/
python3 -m explorer audit --zone "Zona G"   # ¿qué anuncios están inactivos o bloqueados?
python3 -m explorer notify-test         # prueba la notificación
open viewer/index.html                         # visor
```

### Programar la captura diaria

```bash
./scheduling/install_macos.sh        # todos los días a las 8:00
./scheduling/install_macos.sh 9      # o a otra hora
launchctl start com.airbnb-explorer.capture   # probar ahora
./scheduling/uninstall_macos.sh      # detener
```

Si el Mac está dormido a la hora programada, la captura corre al despertar.

### Visor en internet (GitHub Pages)

Con `publish_github_pages` activo, cada captura reconstruye el sitio (visor + datos) y lo sube como un único commit a la rama `gh-pages`, sin tocar `main`. La primera vez:

```bash
python3 -m explorer publish
```

y en GitHub: **Settings → Pages → Deploy from a branch → `gh-pages` / root**. Por defecto la copia pública omite nombres de anfitriones e IDs de anuncios; la copia local los conserva.

### Precios, ingresos y rentabilidad

El visor tiene dos pestañas más:

- **Precios e ingresos:** ingreso mensual estimado por anuncio (precio mediano × ocupación × 30) contra un punto de equilibrio editable, rango de precios por zona (P25, mediana, P75), precio vs. ocupación, tendencia del precio y resumen por zona.
- **Rentabilidad:** una calculadora. Escribes precio, área, administración y canon de la unidad que quieres evaluar, eliges la zona de mercado, y muestra la cascada mensual (ingreso → comisión de Airbnb → operador o limpieza → servicios → administración → predial → mantenimiento), el cap rate en renta corta frente al arriendo tradicional, una grilla de escenarios × gestión y el cap rate de la unidad si rindiera como cada anuncio. Los datos de la unidad se guardan en el navegador.

El canon tradicional por zona y los supuestos de costos por defecto van en `assumptions.json` (opcional, no se sube al repositorio):

```bash
cp assumptions.example.json assumptions.json
```

Los nombres de `zone_rent_per_m2` deben coincidir con el campo `zone` de `listings.json`. Sin canon para una zona, se usa `default_rent_per_m2` (67.000).

## Análisis con Claude (opcional, los sábados)

Con `ai_enabled` activo, la captura del sábado (`ai_weekday`, 5 = sábado) también:
1. lee las reseñas nuevas (pon `reviews_weekday` en 5);
2. le pide a Claude, con `claude -p` y tu suscripción, que clasifique cada reseña nueva en una lista fija de temas (positivos y negativos), escriba una lectura breve de cada anuncio con reseñas nuevas y dos frases parafraseadas;
3. escribe la lectura de cada zona y el veredicto entre zonas a partir de los indicadores (sin texto de reseñas).

El texto de las reseñas se guarda solo hasta analizarlo y luego se borra. Se guardan los temas (`data/review_tags.csv`) y los textos de Claude (`data/ai_insights.json`).

Configuración: copia `config.example.env` como `config.env` (no se sube a git), pon el token de `claude setup-token` en `CLAUDE_CODE_OAUTH_TOKEN` y la fecha en `CLAUDE_TOKEN_MADE`. Si launchd no encuentra `claude`, pon su ruta en `claude_bin` de `settings.json`.

```bash
python3 -m explorer ai --check            # prueba que Claude responde con la suscripción
python3 -m explorer reviews --backfill-text   # una vez: relee 6 meses para el primer análisis
python3 -m explorer ai                    # analiza lo pendiente y escribe la lectura de zonas
```

## Datos generados

| Archivo | Contenido |
|---|---|
| `data/calendar.csv` | Una fila por anuncio × noche × día de observación |
| `data/prices.csv` | Una cotización por anuncio y día: fechas, noches, total, precio por noche, fin de semana o no |
| `data/snapshots.csv` | Una fila por anuncio y captura: estado, noches no disponibles a 7 y 30 días, reseñas, anfitrión |
| `data/raw/` | Respuesta original de cada captura |
| `data/analysis/events.csv` | Reservas y liberaciones detectadas |
| `data/analysis/summary.csv` | Métricas por anuncio |

## Uso responsable

El script visita cada anuncio una vez al día, en orden aleatorio, con pausas largas entre anuncios y un perfil de navegador persistente. No usa proxies ni técnicas para ocultar la automatización.

Los términos de servicio de Airbnb restringen el acceso automatizado. Este proyecto está pensado para uso personal y educativo, con pocos anuncios y una consulta diaria. No publiques los datos capturados ni los identificadores de anuncios de terceros.

## Licencia

MIT

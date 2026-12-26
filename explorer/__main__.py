"""Command line entry point.

    python3 -m explorer capture [--visible] [--only LABEL ...] [--scheduled]
    python3 -m explorer analyze
    python3 -m explorer audit [--zone ZONA]
    python3 -m explorer export-viewer
    python3 -m explorer reviews [--only LABEL ...]
    python3 -m explorer ai [--check | --zones-only]
    python3 -m explorer notify-test
    python3 -m explorer publish
"""
from __future__ import annotations

import argparse
import sys
import traceback

from .config import ANALYSIS_DIR, VIEWER_DATA_JS, load_listings, load_settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="explorer",
                                     description="Seguimiento diario del calendario de anuncios de Airbnb.")
    sub = parser.add_subparsers(dest="command", required=True)

    cap = sub.add_parser("capture", help="captura el calendario de los anuncios de listings.json")
    cap.add_argument("--visible", action="store_true", help="muestra el navegador mientras captura")
    cap.add_argument("--only", nargs="+", metavar="LABEL", help="captura solo estas etiquetas")
    cap.add_argument("--scheduled", action="store_true",
                     help="corrida programada (espera start_delay_minutes si está configurado)")

    sub.add_parser("analyze", help="detecta reservas y genera data/analysis/")
    aud = sub.add_parser("audit", help="señala anuncios bloqueados o inactivos (candidatos a salir)")
    aud.add_argument("--zone", help="solo esta zona (como aparece en listings.json)")
    sub.add_parser("export-viewer", help="regenera viewer/data.js sin capturar")
    rv = sub.add_parser("reviews", help="lee las reseñas (solo datos agregados: origen, idioma, duración, tipo de viaje)")
    rv.add_argument("--only", nargs="+", metavar="LABEL", help="solo estas etiquetas")
    rv.add_argument("--visible", action="store_true")
    rv.add_argument("--backfill-text", action="store_true",
                    help="relee 6 meses aunque ya estén guardadas, para el primer análisis con IA (y la calificación)")
    rv.add_argument("--max", type=int, default=None, help="reseñas por anuncio (por defecto reviews_max de settings.json, 100)")
    ai = sub.add_parser("ai", help="análisis con Claude de las reseñas pendientes y lectura de zonas")
    ai.add_argument("--check", action="store_true", help="solo prueba que Claude responde con la suscripción")
    ai.add_argument("--zones-only", action="store_true", help="solo rehace la lectura de zonas y el veredicto")
    sub.add_parser("notify-test", help="envía una notificación de prueba al canal de ntfy")
    sub.add_parser("publish", help="publica el visor en GitHub Pages (rama gh-pages)")

    args = parser.parse_args(argv)
    settings = load_settings()

    if args.command == "capture":
        from . import notify
        from .capture import run_capture
        listings = load_listings()
        if args.only:
            listings = [l for l in listings if l.label in set(args.only)]
            if not listings:
                raise SystemExit("Ninguna etiqueta de --only está en listings.json.")
        try:
            failures = run_capture(listings, settings, visible=args.visible, scheduled=args.scheduled)
        except Exception as exc:
            notify.send(settings, "Airbnb Explorer · la captura falló",
                        f"{type(exc).__name__}: {exc}"[:500], priority=5, tags=["rotating_light"])
            traceback.print_exc()
            return 2
        return 1 if failures else 0

    if args.command == "analyze":
        import pandas as pd
        from .analysis import run_analysis
        events, summary = run_analysis()
        pd.set_option("display.width", 200, "display.max_columns", 30)
        print(summary.set_index("label").T.to_string())
        print(f"\n{len(events)} eventos. Detalle en {ANALYSIS_DIR}/")
        return 0

    if args.command == "audit":
        from .audit import print_audit, run_audit
        print_audit(run_audit(args.zone))
        return 0

    if args.command == "reviews":
        from .reviews import run_reviews
        listings = load_listings()
        if args.only:
            listings = [l for l in listings if l.label in set(args.only)]
            if not listings:
                raise SystemExit("Ninguna etiqueta de --only está en listings.json.")
        out = run_reviews(listings, visible=args.visible, max_reviews=args.max or int(settings.get("reviews_max", 100)),
                          backfill=args.backfill_text)
        unordered = [o["label"] for o in out if o["found"] and not o.get("recent")]
        print(f"\n{sum(o['new'] for o in out)} reseñas nuevas en {len(out)} anuncios.")
        if unordered:
            print("Atención: en " + ", ".join(unordered) + " no se pudo elegir \"Más recientes\" y las reseñas "
                  "quedaron por relevancia; el perfil puede estar sesgado hacia reseñas en español.")
        return 0

    if args.command == "ai":
        from .ai import AIError, analyse_zones, check, read_pending, run_weekly, token_warning
        try:
            if args.check:
                print("Claude:", check(settings))
            elif args.zones_only:
                analyse_zones(settings)
            else:
                print(f"{len(read_pending())} reseñas pendientes de analizar.")
                print(run_weekly(settings))
        except AIError as exc:
            raise SystemExit(f"IA: {exc}")
        if args.check or args.zones_only:
            warn = token_warning()
            if warn:
                print("Atención:", warn)
        return 0

    if args.command == "export-viewer":
        from .viewer_data import export_viewer_data
        export_viewer_data()
        print(f"Listo: {VIEWER_DATA_JS}")
        return 0

    if args.command == "notify-test":
        from . import notify
        if not settings.get("ntfy_topic"):
            raise SystemExit("Falta ntfy_topic en settings.json.")
        sent = notify.send(settings, "Airbnb Explorer · prueba",
                           "Si ves esto, las notificaciones funcionan.", tags=["tada"])
        print(f"Enviada al canal '{settings['ntfy_topic']}'." if sent else "No se pudo enviar; revisa data/capture.log.")
        return 0 if sent else 1
    if args.command == "publish":
        from .publish import publish_site
        from .viewer_data import export_viewer_data
        export_viewer_data()
        url = publish_site(settings)
        print(f"Publicado. {url or 'Activa GitHub Pages en la rama gh-pages.'}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())

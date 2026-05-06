"""
Demo / smoke-test manual de las tres partes del ejercicio.

Este script no es código de producción: es una forma rápida de ejecutar
get_metrics() sobre un set de eventos representativo y ver el resultado en
consola. Sirve como:

    - Sanity check después de cambiar processor.py / metrics.py / api.py.
    - Documentación ejecutable: el dataset SAMPLE_EVENTS muestra todos los
      casos que el sistema sabe manejar (válidos, inválidos, duplicados).
    - Punto de entrada para reviewers que quieren "ver funcionar" el código
      sin levantar el servidor HTTP de server.py.

Para ejecutarlo:

    python main.py

Lo que verás:

    Cuatro bloques etiquetados con diferentes combinaciones de filtros, cada
    uno con el JSON completo de get_metrics() (filters + processing + metrics).
"""

import json
from api import get_metrics

# Dataset de demo. Está construido a propósito para cubrir todos los
# caminos que validate_event y process_events distinguen:
#
#   - 3 product_view válidos en 2 países (CR, MX) y 2 días distintos
#     → permite probar filtros de country y de fecha por separado
#   - 1 add_to_cart válido (cubre el tercer event_type)
#   - 3 purchases válidas → generan revenue, top_products y buyers
#   - 1 purchase duplicada (mismo event_id que evt_005) → debe contarse en
#     duplicated_events y NO doblar las métricas
#   - 4 inválidos, uno por cada regla de validate_event:
#       missing user_id, bad event_type, purchase con price=0, bad timestamp
#
# Si en el futuro añadimos una nueva regla de validación, conviene añadir
# aquí también un evento que la dispare: este fichero documenta de facto el
# contrato que el sistema honra.
SAMPLE_EVENTS = [
    # valid product views
    {"event_id": "evt_001", "user_id": "u_1", "event_type": "product_view",  "product_id": "p_10", "timestamp": "2026-05-03T10:00:00Z", "price": 0,     "country": "CR"},
    {"event_id": "evt_002", "user_id": "u_2", "event_type": "product_view",  "product_id": "p_10", "timestamp": "2026-05-03T10:05:00Z", "price": 0,     "country": "CR"},
    {"event_id": "evt_003", "user_id": "u_3", "event_type": "product_view",  "product_id": "p_20", "timestamp": "2026-05-04T09:00:00Z", "price": 0,     "country": "MX"},
    # valid add_to_cart
    {"event_id": "evt_004", "user_id": "u_1", "event_type": "add_to_cart",   "product_id": "p_10", "timestamp": "2026-05-03T10:10:00Z", "price": 0,     "country": "CR"},
    # valid purchases
    {"event_id": "evt_005", "user_id": "u_1", "event_type": "purchase",      "product_id": "p_10", "timestamp": "2026-05-03T10:15:00Z", "price": 49.99, "country": "CR"},
    {"event_id": "evt_006", "user_id": "u_2", "event_type": "purchase",      "product_id": "p_10", "timestamp": "2026-05-03T11:00:00Z", "price": 49.99, "country": "CR"},
    {"event_id": "evt_007", "user_id": "u_3", "event_type": "purchase",      "product_id": "p_20", "timestamp": "2026-05-04T09:30:00Z", "price": 99.00, "country": "MX"},
    # duplicate (mismo event_id que evt_005 → debe ir a duplicated_events)
    {"event_id": "evt_005", "user_id": "u_1", "event_type": "purchase",      "product_id": "p_10", "timestamp": "2026-05-03T10:15:00Z", "price": 49.99, "country": "CR"},
    # invalid – missing user_id
    {"event_id": "evt_008",                   "event_type": "product_view",  "product_id": "p_30", "timestamp": "2026-05-03T12:00:00Z", "price": 0,     "country": "CR"},
    # invalid – bad event_type ("checkout" no está en VALID_EVENT_TYPES)
    {"event_id": "evt_009", "user_id": "u_4", "event_type": "checkout",      "product_id": "p_10", "timestamp": "2026-05-03T12:05:00Z", "price": 0,     "country": "CR"},
    # invalid – purchase con price = 0 (regla "purchase requires price > 0")
    {"event_id": "evt_010", "user_id": "u_5", "event_type": "purchase",      "product_id": "p_10", "timestamp": "2026-05-03T12:10:00Z", "price": 0,     "country": "CR"},
    # invalid – timestamp no parseable
    {"event_id": "evt_011", "user_id": "u_6", "event_type": "product_view",  "product_id": "p_10", "timestamp": "not-a-date",           "price": 0,     "country": "CR"},
]


def display(label: str, data: dict) -> None:
    """
    Imprime un bloque etiquetado con el JSON formateado.

    Solo se usa para mejorar la legibilidad de la salida: marco con '=',
    título y JSON con indent=2. ensure_ascii=False permite ver caracteres
    no-ASCII (acentos, emojis) tal cual, en vez de escapados como \\uXXXX.
    """
    print(f"\n{'='*60}")
    print(f"  {label}")
    print('='*60)
    print(json.dumps(data, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    # Las cuatro invocaciones cubren la matriz de filtros:
    #
    #   sin filtros        → métricas globales del lote completo
    #   solo country       → métricas de un país concreto
    #   solo fechas        → métricas de un día concreto
    #   country + fechas   → intersección de ambos filtros
    #
    # Comparar las cuatro salidas a ojo es la forma más rápida de detectar
    # regresiones en la lógica de filtrado de api.py.

    # All events, no filter
    result = get_metrics(SAMPLE_EVENTS)
    display("All events – no filter", result)

    # Filter by country
    result_cr = get_metrics(SAMPLE_EVENTS, country="CR")
    display("Filtered by country=CR", result_cr)

    # Filter by date range (un solo día completo en UTC)
    result_date = get_metrics(
        SAMPLE_EVENTS,
        from_date="2026-05-03T00:00:00Z",
        to_date="2026-05-03T23:59:59Z",
    )
    display("Filtered by date 2026-05-03", result_date)

    # Both filters (intersección: solo CR ese día)
    result_both = get_metrics(
        SAMPLE_EVENTS,
        country="CR",
        from_date="2026-05-03T00:00:00Z",
        to_date="2026-05-03T23:59:59Z",
    )
    display("country=CR + date 2026-05-03", result_both)

"""
Parte 3 — get_metrics: orquestador validación + filtrado + métricas.

Este módulo es la "API" del sistema: la función pública que une las dos
partes anteriores y aplica los filtros de país y rango temporal. No depende
de ningún framework HTTP — devuelve un dict que server.py serializa como
JSON cuando se expone vía HTTP.

Pipeline interno:

    eventos crudos
         │
         ▼
    process_events()      ← Parte 1: valida + deduplica
         │
         ▼
    eventos válidos únicos
         │
         ▼
    filtros country / from_date / to_date
         │
         ▼
    calculate_metrics()   ← Parte 2: agregaciones de negocio
         │
         ▼
    {filters, processing, metrics}

Por qué filtrar **después** de validar y deduplicar (y no al revés):

    - Si filtráramos antes, los contadores de "duplicated_events" e
      "invalid_events" se calcularían sobre un subconjunto y perderían
      sentido como diagnóstico de calidad de datos del lote completo.
    - Validar es más barato que parsear timestamps para comparar; pasar
      primero por el filtro barato (validez) deja menos trabajo al caro
      (parseo de fechas).
"""

from datetime import datetime, timezone
from processor import process_events
from metrics import calculate_metrics


def _parse_dt(value: str | None) -> datetime | None:
    """
    Parsea una fecha ISO 8601 a datetime *aware* (con tzinfo).

    Reglas:
        - None → None (filtro ausente, no es error).
        - String sin tzinfo → se asume UTC. Esto evita comparar datetimes
          naive vs aware (TypeError) más adelante.
        - String inválido → ValueError con mensaje útil. Se propaga al
          llamador para que devuelva un 400, no un 500.

    El reemplazo "Z" → "+00:00" es el mismo truco que en processor.py:
    fromisoformat no acepta el sufijo "Z" en versiones antiguas de Python.
    """
    if value is None:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError(f"Invalid date format: {value!r}. Use ISO 8601.") from exc


def _event_ts(event: dict) -> datetime:
    """
    Extrae el timestamp del evento como datetime aware.

    Se asume que el evento ya pasó por validate_event, así que el campo
    timestamp existe y es parseable. Si no fuera así, lanzaría ValueError
    o KeyError — pero ese contrato lo garantiza process_events upstream.
    """
    raw = event["timestamp"].replace("Z", "+00:00")
    dt = datetime.fromisoformat(raw)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def get_metrics(
    events: list[dict],
    country: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
) -> dict:
    """
    Valida los eventos y devuelve métricas de negocio, opcionalmente filtradas.

    Args:
        events:    Lista cruda de eventos. Los inválidos se descartan
                   silenciosamente (se cuentan en `processing.invalid_events`).
        country:   Código ISO de país, ej. "CR". Si se pasa, solo se incluyen
                   eventos con ese country exacto.
        from_date: Cota inferior inclusiva en ISO 8601.
                   Ej: "2026-05-01T00:00:00Z".
        to_date:   Cota superior inclusiva en ISO 8601.
                   Ej: "2026-05-31T23:59:59Z".

    Returns:
        {
            "filters": {
                "country":   <valor pasado o None>,
                "from_date": <valor pasado o None>,
                "to_date":   <valor pasado o None>
            },
            "processing": {
                "total_events":      int,
                "valid_events":      int,
                "invalid_events":    int,
                "duplicated_events": int
            },
            "metrics": {
                "total_revenue":   float,
                "purchases":       int,
                "unique_users":    int,
                "conversion_rate": float,
                "top_products":    list[dict]
            }
        }

        Se devuelven los tres bloques (filters, processing, metrics) en
        lugar de solo metrics porque el cliente del endpoint normalmente
        quiere saber tanto el resultado como la calidad del input que lo
        produjo (cuántos eventos se descartaron, etc).

    Raises:
        ValueError: si from_date o to_date no son ISO 8601 válidos. El
                    server (server.py) traduce este error a HTTP 400.
    """
    # Parseamos las fechas al inicio para fallar rápido si vienen mal.
    # Si el filtro no se pasó, devuelve None y el bucle lo trata como ausente.
    from_dt = _parse_dt(from_date)
    to_dt = _parse_dt(to_date)

    # Parte 1: validación + deduplicación. Las cuentas (total/valid/invalid/
    # duplicated) se calculan sobre el lote completo, antes de filtrar.
    result = process_events(events)
    valid = result.pop("_valid")  # extraemos los válidos para filtrarlos

    # Filtro en una sola pasada: aplicamos country y rango temporal a la
    # vez. Si no hay filtros activos, este bucle solo copia la lista, lo
    # cual es despreciable comparado con calculate_metrics.
    filtered: list[dict] = []
    for ev in valid:
        if country and ev.get("country") != country:
            continue
        if from_dt or to_dt:
            # Solo parseamos el timestamp si hay filtros temporales.
            # Microoptimización: parsear datetimes no es gratis cuando
            # el lote es grande.
            ts = _event_ts(ev)
            if from_dt and ts < from_dt:
                continue
            if to_dt and ts > to_dt:
                continue
        filtered.append(ev)

    return {
        # Echo de los filtros aplicados: útil para debugging y para que el
        # cliente confirme qué interpretó el servidor (sobre todo con CDN
        # cacheando: la respuesta es self-describing).
        "filters": {
            "country": country,
            "from_date": from_date,
            "to_date": to_date,
        },
        # Diagnóstico de calidad de datos del lote completo (sin filtrar).
        "processing": result,
        # Métricas calculadas sobre los eventos filtrados.
        "metrics": calculate_metrics(filtered),
    }

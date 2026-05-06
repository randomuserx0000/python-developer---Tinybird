"""
Parte 1 — Validación y deduplicación de eventos.

Este módulo es la primera línea de defensa del pipeline. Recibe eventos crudos
(tal como llegarían del cliente o de un productor) y los clasifica en tres
categorías mutuamente excluyentes:

    - válidos     → cumplen el contrato y son únicos por event_id
    - inválidos   → fallan alguna regla de validación
    - duplicados  → válidos, pero su event_id ya se vio en este lote

Por qué importa hacerlo aquí (y no solo en Tinybird):

    - Los eventos malformados nunca deberían viajar por la red ni ocupar
      espacio en la Data Source. Filtrarlos en el cliente ahorra ingesta y
      hace los dashboards más limpios.
    - La deduplicación por event_id en local atrapa el caso típico de
      "reintenté porque no recibí ACK". Aunque Tinybird también deduplica con
      ReplacingMergeTree, hacerlo aquí evita gasto de ingesta innecesario.

Contrato esperado del evento:

    {
        "event_id":   str,    # obligatorio, no vacío
        "user_id":    str,    # obligatorio, no vacío
        "event_type": str,    # uno de VALID_EVENT_TYPES
        "timestamp":  str,    # ISO 8601, acepta sufijo "Z"
        "product_id": str,    # opcional para algunos tipos
        "price":      number, # obligatorio y > 0 si event_type == "purchase"
        "country":    str,    # opcional aquí, requerido en la API
    }
"""

from datetime import datetime, timezone

# Conjunto cerrado de tipos válidos. Cualquier otro valor se rechaza.
# Si en el futuro aparece un nuevo tipo (ej. "wishlist_add"), basta con
# añadirlo aquí; validate_event lo reconocerá automáticamente.
VALID_EVENT_TYPES = {"product_view", "add_to_cart", "purchase"}


def validate_event(event: dict) -> tuple[bool, str]:
    """
    Valida un único evento contra el contrato.

    Devuelve (True, "") si pasa todas las reglas, o (False, motivo) con un
    mensaje legible cuando falla. El motivo se incluye en logs y en el campo
    `_error` que añade process_events, lo que facilita el triage.

    Reglas aplicadas, en orden (fail-fast: lo más barato y restrictivo primero):

        1. event_id presente y truthy   (descarta None, "", 0)
        2. user_id  presente y truthy
        3. event_type ∈ VALID_EVENT_TYPES
        4. timestamp parseable como ISO 8601 (admite sufijo "Z" estilo JS)
        5. Si event_type == "purchase" → price > 0
    """
    if not event.get("event_id"):
        return False, "missing event_id"
    if not event.get("user_id"):
        return False, "missing user_id"
    if event.get("event_type") not in VALID_EVENT_TYPES:
        return False, f"invalid event_type: {event.get('event_type')!r}"
    try:
        # datetime.fromisoformat de stdlib no aceptaba el sufijo "Z" hasta
        # Python 3.11. Reemplazarlo por "+00:00" es portable y semánticamente
        # equivalente (ambos representan UTC).
        ts = event["timestamp"]
        datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (KeyError, ValueError, AttributeError):
        # KeyError       → no había timestamp
        # ValueError     → string no parseable
        # AttributeError → timestamp no era string (None, int, etc.)
        return False, "invalid timestamp"
    if event.get("event_type") == "purchase" and not (event.get("price", 0) > 0):
        # Una compra con precio 0 (o ausente) no aporta a revenue y casi
        # siempre indica un bug en el productor. Mejor rechazarla que
        # contaminar las métricas.
        return False, "purchase requires price > 0"
    return True, ""


def process_events(events: list[dict]) -> dict:
    """
    Clasifica un lote de eventos y devuelve un resumen + los válidos únicos.

    Flujo por evento:

        evento ── validate_event() ──┬── inválido ──> lista invalid (con _error)
                                     │
                                     └── válido ────┬── event_id nuevo ──> valid
                                                    └── event_id repetido ─> duplicated

    Decisiones de diseño:

        - Los duplicados se cuentan **solo entre válidos**. Un evento inválido
          que casualmente repita event_id se reporta como inválido, no como
          duplicado: así el contador de duplicados refleja reintentos reales,
          no basura.
        - Se conserva la **primera** aparición de cada event_id (las siguientes
          van a `duplicated`). Mismo criterio que pipe_dedup en Tinybird:
          reintentos no deben sobrescribir el original.
        - Se devuelve `_valid` (con guion bajo) para que la capa superior
          (api.py) aplique filtros de país/fecha sin re-validar. El prefijo
          "_" señala que es interno y no parte del contrato público de la API.

    Returns:
        {
            "total_events":      int,   # tamaño del input
            "valid_events":      int,   # válidos y únicos
            "invalid_events":    int,   # rechazados por validate_event
            "duplicated_events": int,   # válidos pero event_id repetido
            "_valid":            list,  # eventos válidos únicos (uso interno)
        }
    """
    seen_ids: set[str] = set()
    valid: list[dict] = []
    invalid: list[dict] = []
    duplicated: list[dict] = []

    for event in events:
        is_valid, reason = validate_event(event)
        if not is_valid:
            # Anotamos el motivo en el propio evento para que un consumidor
            # downstream pueda hacer triage sin re-ejecutar la validación.
            invalid.append({**event, "_error": reason})
            continue

        eid = event["event_id"]
        if eid in seen_ids:
            duplicated.append(event)
        else:
            seen_ids.add(eid)
            valid.append(event)

    return {
        "total_events": len(events),
        "valid_events": len(valid),
        "invalid_events": len(invalid),
        "duplicated_events": len(duplicated),
        # internal: deduplicated valid events for downstream use
        "_valid": valid,
    }

"""
Parte 2 — Cálculo de métricas de negocio sobre eventos validados.

Este módulo asume que los eventos que recibe ya pasaron por process_events
(validados y deduplicados). No vuelve a validar: confía en su input. Esa
separación de responsabilidades es deliberada — mezclar validación con
agregación haría más difícil testar cada pieza por separado.

Métricas calculadas:

    total_revenue   → suma de price de todas las compras
    purchases       → número total de eventos de compra
    unique_users    → usuarios distintos que aparecen en cualquier evento
    conversion_rate → buyers / viewers (a nivel de usuarios únicos, no eventos)
    top_products    → productos rankeados por nº de compras (revenue desempata)

Detalle importante sobre `conversion_rate`:

    Se mide a nivel de **usuarios únicos**, no de eventos. Un usuario que ve
    un producto 5 veces y compra 1 cuenta como 1 viewer + 1 buyer, no como
    5/1. Esta es la definición estándar en e-commerce y la que devolverá
    Tinybird con uniqIf(user_id, ...).
"""

from collections import defaultdict


def calculate_metrics(events: list[dict]) -> dict:
    """
    Calcula las 5 métricas en una única pasada por la lista de eventos.

    Estrategia: en vez de hacer N filtros separados (uno por métrica), se
    recorre la lista una sola vez y se acumula en estructuras especializadas.
    Para un lote pequeño da igual; para uno grande es la diferencia entre
    O(N) y O(5N).

    Estructuras acumuladoras y por qué cada una:

        unique_users           → set: necesitamos cardinalidad, no orden ni cuenta
        product_views          → set de user_id que vieron *algún* producto
                                 (denominador del conversion rate)
        product_buyers         → set de user_id que compraron *algo*
                                 (numerador del conversion rate)
        product_purchase_count → dict producto → nº compras (para top_products)
        product_revenue        → dict producto → revenue acumulado (desempate)

    Por qué dos sets distintos para viewers y buyers:

        Necesitamos saber cuántos usuarios distintos vieron y cuántos
        distintos compraron. Si usáramos contadores simples, no podríamos
        deduplicar por usuario.
    """
    total_revenue = 0.0
    purchases = 0
    unique_users: set[str] = set()
    product_views: set[str] = set()
    product_buyers: set[str] = set()
    product_purchase_count: dict[str, int] = defaultdict(int)
    product_revenue: dict[str, float] = defaultdict(float)

    for event in events:
        # Todo evento aporta a unique_users, sin importar su tipo.
        unique_users.add(event["user_id"])
        etype = event["event_type"]
        pid = event.get("product_id")

        if etype == "product_view" and pid:
            # Un product_view sin product_id no nos sirve para conversion
            # ni para top_products. Lo ignoramos silenciosamente: la
            # validación estructural ya pasó en processor.py.
            product_views.add(event["user_id"])

        if etype == "purchase":
            # float() defensivo: si por algún motivo el price viene como
            # string ("49.99"), no queremos petar el cálculo.
            price = float(event.get("price", 0))
            total_revenue += price
            purchases += 1
            product_buyers.add(event["user_id"])
            if pid:
                product_purchase_count[pid] += 1
                product_revenue[pid] += price

    viewers = len(product_views)
    buyers = len(product_buyers)
    # Guardamos contra división por cero: si nadie vio productos, la tasa
    # de conversión es 0 por convención (no NaN, no None).
    conversion_rate = round(buyers / viewers, 4) if viewers > 0 else 0.0

    # Ranking determinista: primero por nº de compras (desc), después por
    # revenue (desc) para romper empates. Importante que sea determinista:
    # facilita tests reproducibles y permite cachear la respuesta en CDN.
    top_products = sorted(
        product_purchase_count.keys(),
        key=lambda p: (product_purchase_count[p], product_revenue[p]),
        reverse=True,
    )
    top_products_detail = [
        {
            "product_id": p,
            "purchases": product_purchase_count[p],
            "revenue": round(product_revenue[p], 2),
        }
        for p in top_products
    ]

    # round() en los dos campos monetarios para evitar arrastrar errores de
    # punto flotante (49.99 + 49.99 = 99.98000000000001 en float64).
    return {
        "total_revenue": round(total_revenue, 2),
        "purchases": purchases,
        "unique_users": len(unique_users),
        "conversion_rate": conversion_rate,
        "top_products": top_products_detail,
    }

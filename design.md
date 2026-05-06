# Parte 4 – Diseño Tinybird

> Este documento responde a las cuatro preguntas del enunciado: **cómo modelar**,
> **qué pipes crear**, **cómo evitar duplicados** y **cómo escalar**. Cada decisión
> se explica desde el "qué hace", el "por qué se elige" y el "qué pasaría si no lo
> hiciéramos así". Las consideraciones de seguridad se mencionan brevemente y se
> desarrollan en [`secure-by-design.md`](./secure-by-design.md).

---

## 0. Contexto previo: qué es Tinybird y por qué importa

Tinybird es una capa gestionada sobre **ClickHouse**, una base de datos columnar
orientada a analítica en tiempo real. Esto condiciona el diseño:

- **Columnar**: las queries que tocan pocas columnas son baratas; las que hacen
  `SELECT *` desperdician I/O. Por eso el schema se piensa *por columna*, no por
  fila.
- **Inserts en bloque, no transaccionales**: ClickHouse asume ingesta masiva y
  *append-only*. Los `UPDATE`/`DELETE` existen pero son operaciones pesadas. La
  deduplicación no se hace con `UNIQUE`, sino con motores especializados.
- **Eventualmente consistente en merges**: los datos recién insertados son
  visibles de inmediato, pero las optimizaciones del motor (compactación,
  deduplicación física) ocurren en background. El diseño debe asumir que
  duplicados *temporales* coexisten.
- **Plan Developer = recursos acotados**: 3 vCPU, 25 GB de storage, 55 QPS. Cada
  decisión se evalúa también por su coste en estos tres ejes.

Con esto en mente, vamos a las cuatro preguntas.

---

## 1. Cómo modelar en Tinybird

Una sola Data Source `ecommerce_events_raw` recibe el stream tal cual llega:

```
SCHEMA >
    event_id      String,
    user_id       String,           -- hasheado en origen (SHA256), no PII en claro
    event_type    LowCardinality(String),
    product_id    String,
    timestamp     DateTime,         -- timestamp del evento (cliente)
    price         Float64,
    country       LowCardinality(String),
    ingested_at   DateTime DEFAULT now(),
    source_token  LowCardinality(String)

ENGINE = ReplacingMergeTree(ingested_at)
ENGINE_PARTITION_KEY = toYYYYMM(timestamp)
ENGINE_SORTING_KEY   = (country, event_type, timestamp, event_id)
```

> **¿Por qué una sola Data Source y no varias (una por tipo de evento)?**
> Separar tablas por `event_type` parece "ordenado", pero rompería las queries
> que cruzan tipos (p.ej. *conversion rate* necesita `product_view` y `purchase`
> juntos). Con una sola tabla y `LowCardinality(event_type)` el filtro es
> prácticamente gratis y el join se vuelve innecesario.

### 1.1 `ReplacingMergeTree(ingested_at)` — el motor

Es uno de los motores de la familia *MergeTree* de ClickHouse. Funciona así:

1. Cada inserción crea un *part* (fichero columnar inmutable en disco).
2. En background, ClickHouse fusiona parts del mismo partition para optimizar
   lecturas.
3. Durante esa fusión, `ReplacingMergeTree` detecta filas con la **misma sorting
   key** y **descarta todas menos una**: la que tenga el valor más alto en la
   columna de versión (aquí, `ingested_at`).

**Por qué `ingested_at` y no `timestamp` como versión:**

- **Operacional**: `ingested_at` es monotónico respecto a la llegada al sistema.
  `timestamp` puede venir desordenado (móviles offline reenvían eventos viejos)
  y produciría "ganadores" arbitrarios.
- **Seguridad**: `timestamp` lo controla el cliente y puede falsificarse. Si lo
  usáramos como versión, un atacante podría enviar un duplicado con
  `timestamp=2099-01-01` y *machacar* la fila legítima. Detalle en
  `secure-by-design.md` §1.

**Limitación importante**: el motor deduplica solo *eventualmente*, cuando le
toca el merge. Entre el insert y el merge pueden pasar minutos y haber
duplicados visibles. Por eso necesitamos también dedup en query (sección 2.1).

### 1.2 `PARTITION BY toYYYYMM(timestamp)` — partición física

ClickHouse divide la tabla físicamente en directorios por mes. Cuando una query
filtra por rango de fechas, el motor descarta enteras las particiones fuera del
rango sin leerlas (*partition pruning*).

**Por qué mensual y no diaria**:

- Granularidad diaria → ~365 particiones/año → metadata explosiva y merges
  fragmentados.
- Granularidad mensual → 12 partes/año, suficiente pruning para queries de
  dashboards (que rara vez cruzan más de 2-3 meses).

**Por qué basado en `timestamp` y no `ingested_at`**: las queries de negocio
filtran por *cuándo ocurrió el evento*, no por cuándo lo recibimos. El pruning
debe alinearse con el patrón de acceso real.

### 1.3 `ORDER BY (country, event_type, timestamp, event_id)` — sorting key

El sorting key define **dos cosas a la vez** en MergeTree:

1. **El orden físico** en disco dentro de cada part.
2. **El índice primario disperso** (una marca cada 8192 filas, por defecto).

Un filtro que aprovecha el prefijo del sorting key reduce las filas escaneadas
de millones a miles. La regla práctica: **lo que más se filtra va primero**.

Análisis del orden elegido:

| Posición | Columna | Razón |
|---|---|---|
| 1 | `country` | Endpoints `required=True` → siempre presente. Máximo pruning. |
| 2 | `event_type` | Casi todas las métricas filtran por `purchase`. Cardinalidad baja. |
| 3 | `timestamp` | Filtros por rango temporal. Útil tras los dos primeros. |
| 4 | `event_id` | **Necesario** para que `ReplacingMergeTree` deduplique por evento. |

> **Sutileza**: en `ReplacingMergeTree` la sorting key **es** la clave de
> deduplicación. Si pusiéramos solo `(country, event_type, timestamp)` sin
> `event_id`, el motor consideraría duplicados dos eventos distintos que
> casualmente compartieran país, tipo y timestamp. Por eso `event_id` cierra la
> tupla.

### 1.4 `LowCardinality(String)` — diccionario implícito

Wrapper que internamente almacena cada string como un entero pequeño que apunta
a un diccionario. Beneficios:

- **Storage**: ~10× menos disco que un `String` normal con valores repetidos.
- **CPU**: filtros de igualdad se hacen sobre enteros, no sobre strings.
- **Cache hit**: el diccionario cabe en RAM, los enteros también → muy poca
  presión sobre el cache de disco.

Aplicable cuando la cardinalidad es baja-media (regla de oro: <10.000 valores
únicos). Aquí: 3 tipos de evento, ~200 países, decenas de tokens. Perfecto.

> **No usar en `event_id` ni `user_id`**: cardinalidad alta → el diccionario
> crecería sin límite y *empeoraría* el rendimiento.

### 1.5 `ingested_at` y `source_token` — columnas de trazabilidad

No vienen del cliente; las añade el sistema.

- **`ingested_at DEFAULT now()`**: timestamp del momento de la inserción. Triple
  uso:
  - Versión para `ReplacingMergeTree` (sección 1.1).
  - Métrica de lag end-to-end (`ingested_at - timestamp`).
  - Auditoría: ¿cuándo entró este evento?
- **`source_token`**: qué token de ingesta produjo la fila. Permite rollback
  selectivo si un productor se rompe (`DELETE WHERE source_token = 'broken-app'`)
  y alimenta las reglas de detección de abuso descritas en
  `secure-by-design.md` §6.

---

## 2. Qué pipes crear

En Tinybird, un **pipe** es una secuencia de nodos SQL encadenables que termina
publicándose como endpoint HTTP o como Materialized View. Los pipes son la
unidad de composición y de cacheo.

### 2.1 `pipe_dedup` — deduplicación en tiempo de query

`ReplacingMergeTree` deduplica en background, pero entre inserción y merge
pueden coexistir duplicados. Si los endpoints leyeran la raw directamente,
contarían eventos repetidos. Este pipe resuelve el problema **en cada lectura**:

```sql
NODE dedup
SQL >
  SELECT
    event_id,
    argMin(user_id,      ingested_at) AS user_id,
    argMin(event_type,   ingested_at) AS event_type,
    argMin(product_id,   ingested_at) AS product_id,
    argMin(timestamp,    ingested_at) AS timestamp,
    argMin(price,        ingested_at) AS price,
    argMin(country,      ingested_at) AS country
  FROM ecommerce_events_raw
  GROUP BY event_id
```

**Cómo leerlo**:

- `argMin(col, ingested_at)`: agregación que devuelve el valor de `col`
  correspondiente a la fila con **menor** `ingested_at` dentro del grupo. Es
  decir, **la primera versión que recibimos**.
- `GROUP BY event_id`: colapsa todas las apariciones del mismo `event_id` a una
  sola fila.

**Por qué "la primera" y no "la última"**:

- Reintentos de red llegan con un `ingested_at` mayor que el original. El cliente
  no cambió de opinión: solo no recibió el ACK. Quedarse con el primero es
  semánticamente correcto.
- Un atacante que conozca un `event_id` podría enviar una versión modificada
  (precio inflado, otro `user_id`). Quedarse con el primero hace que esa
  inyección no surta efecto. Más detalle en `secure-by-design.md` §1.

> **Alternativa descartada: `SELECT ... FINAL`**.
> ClickHouse soporta `FROM tabla FINAL`, que aplica el merge en tiempo de query.
> Es más conciso pero (a) tiene peor optimización en algunos casos y (b) ata el
> diseño al motor concreto. Con `argMin` explícito, si mañana migramos a
> `MergeTree` puro o a otro motor, los pipes downstream no cambian.

### 2.2 `pipe_metrics` — endpoint API de las 5 métricas

```sql
NODE metrics
SQL >
  %
  WITH dedup AS (
    SELECT * FROM pipe_dedup
    WHERE country = {{ String(country, required=True) }}
      {% if defined(from_date) %} AND timestamp >= {{ DateTime(from_date) }} {% end %}
      {% if defined(to_date)   %} AND timestamp <= {{ DateTime(to_date)   }} {% end %}
      AND timestamp >= now() - INTERVAL 90 DAY
  )
  SELECT
    sumIf(price,   event_type = 'purchase')               AS total_revenue,
    countIf(       event_type = 'purchase')               AS purchases,
    uniqExact(user_id)                                    AS unique_users,
    if(uniqIf(user_id, event_type = 'product_view') > 0,
       uniqIf(user_id, event_type = 'purchase')
       / uniqIf(user_id, event_type = 'product_view'),
       0)                                                 AS conversion_rate
  FROM dedup
```

**Lectura por bloques**:

- **`%` al inicio**: marca el nodo como *templated* — habilita el lenguaje de
  plantillas de Tinybird (`{{ }}`, `{% %}`).
- **`String(country, required=True)`**: parámetro tipado y obligatorio. Tinybird
  lo valida y lo escapa antes de la inyección en SQL → no hay riesgo de SQL
  injection aunque el valor venga de query string.
- **`AND timestamp >= now() - INTERVAL 90 DAY`**: cota dura. Aunque el cliente
  no pase `from_date`, no permitimos escanear más de 90 días. Razón en
  `secure-by-design.md` §3 (anti-DoS por queries enormes).

**Por qué `sumIf`/`countIf`/`uniqIf` y no `WHERE`+`GROUP BY`**:

- Las funciones `*If` aplican el filtro **dentro del paso de agregación**, en un
  solo recorrido sobre los datos.
- La alternativa con subqueries y `WHERE event_type='purchase'` repetiría el
  scan por cada métrica.

**Por qué `uniqExact` y no `uniq`**:

- `uniq` usa HyperLogLog → estimado, ~1% de error, muy barato.
- `uniqExact` cuenta exactamente → más caro, pero `unique_users` es métrica de
  negocio que aparece en facturación/reporting; no toleramos error.
- En la MV de la sección 4 sí usaremos `uniqState` (HLL) porque allí el ahorro
  es masivo y la precisión es suficiente para dashboards.

### 2.3 `pipe_top_products` — endpoint API de ranking

```sql
NODE top_products
SQL >
  %
  SELECT
    product_id,
    countIf(event_type = 'purchase') AS purchases,
    sumIf(price, event_type = 'purchase') AS revenue
  FROM pipe_dedup
  WHERE event_type = 'purchase'
    AND country = {{ String(country, required=True) }}
    {% if defined(from_date) %} AND timestamp >= {{ DateTime(from_date) }} {% end %}
    {% if defined(to_date)   %} AND timestamp <= {{ DateTime(to_date)   }} {% end %}
    AND timestamp >= now() - INTERVAL 90 DAY
  GROUP BY product_id
  ORDER BY purchases DESC, revenue DESC
  LIMIT least({{ Int32(limit, 10) }}, 100)
```

**Detalles relevantes**:

- **Doble filtro `event_type='purchase'`**: una vez en el `WHERE` (para pruning
  por sorting key) y otra implícita en `countIf`/`sumIf`. El planner lo
  simplifica; el resultado es un único scan eficiente.
- **`ORDER BY purchases DESC, revenue DESC`**: el segundo criterio rompe
  empates de forma determinista (importante para tests reproducibles y para
  cacheo en CDN: misma URL → misma respuesta byte-a-byte).
- **`least({{ Int32(limit, 10) }}, 100)`**: el cliente puede pedir su `limit`
  pero acotamos el techo a 100. Sin esta cota, un cliente malicioso pediría
  `limit=10000000` y forzaría a Tinybird a materializar (y serializar) un
  resultset enorme.

---

## 3. Cómo evitar duplicados

La pregunta del enunciado tiene trampa: en un sistema distribuido, los
duplicados llegan **por muchas vías** (reintentos de red, replays accidentales,
inyección maliciosa). No basta con un único mecanismo. Defensa en profundidad,
en cuatro capas:

| Capa | Mecanismo | Qué clase de duplicado elimina |
|---|---|---|
| 1. Cliente | `validate_event` (Parte 1) | Eventos malformados antes incluso de viajar |
| 2. Transporte | HTTPS + token write-only por productor | Inyección por terceros |
| 3. Motor | `ReplacingMergeTree(ingested_at)` | Duplicados físicos (eventualmente, en merge) |
| 4. Query | `pipe_dedup` con `argMin` | Duplicados aún no fusionados (ventana temporal) |

**Por qué necesitamos las 4** (no son redundantes — cada una cubre un fallo de
la siguiente):

- Si **solo capa 1**: un reintento de red genera duplicados; el cliente no sabe
  si el primer envío llegó.
- Si **solo capa 3**: durante la ventana entre insert y merge (minutos),
  duplicados son visibles → doble conteo.
- Si **solo capa 4**: el storage crece sin límite porque nadie compacta físico.
- Capas 3 y 4 **juntas**: el motor compacta cuando puede; el pipe garantiza
  consistencia *ya* en lectura. Storage acotado + lecturas correctas.

**Regla de oro del diseño**: **ningún pipe lee de la tabla raw directamente**.
Todos los endpoints, MVs y nodos leen de `pipe_dedup`. Esto es lo que hace que
el sistema sea correcto incluso ante duplicados pendientes de merge.

---

## 4. Cómo escalar

Las restricciones del plan Developer son **3 vCPU, 3 thread/req, 55 QPS,
25 GB**. El reto: cómo servir tráfico de producción sin tocar el tier. Cuatro
palancas, en orden de impacto:

### 4.1 Materialized Views con estados de agregación (`*State`/`*Merge`)

> **Conceptualmente, esta es la palanca más importante del documento.**

Una *Materialized View* en ClickHouse **no** es como en Postgres (snapshot
periódico). Es un **trigger de inserción**: cada vez que entra una fila en la
tabla origen, la MV ejecuta su `SELECT` sobre esa fila y *appendea* el
resultado en una tabla destino. **El cómputo se mueve de query-time a
ingest-time**.

Pero hay un problema: **muchas agregaciones no son combinables**. Si pre-agregas
por hora y luego quieres total del día, `SUM` se puede sumar… pero
`uniq(usuarios_hora_1) + uniq(usuarios_hora_2) ≠ uniq(usuarios_día)`, porque
los conjuntos solapan.

**La solución de ClickHouse: estados de agregación**. En vez de guardar el
*resultado*, guarda el *estado interno* de la agregación (para `uniq`, un
sketch HyperLogLog). Esos estados sí son combinables:

```sql
-- mv_metrics_hourly (Materialized View que escribe a una tabla _agg)
SELECT
    country,
    toStartOfHour(timestamp)                          AS hour,
    sumState(if(event_type='purchase', price, 0))     AS revenue_state,
    countIfState(event_type='purchase')               AS purchases_state,
    uniqState(user_id)                                AS users_state,
    uniqIfState(user_id, event_type='purchase')       AS buyers_state,
    uniqIfState(user_id, event_type='product_view')   AS viewers_state
FROM pipe_dedup
GROUP BY country, hour
```

Y al consultar, se "cierra" el estado con `*Merge`:

```sql
SELECT
  sumMerge(revenue_state)                                       AS total_revenue,
  countMerge(purchases_state)                                   AS purchases,
  uniqMerge(users_state)                                        AS unique_users,
  uniqMerge(buyers_state) / nullIf(uniqMerge(viewers_state), 0) AS conversion_rate
FROM mv_metrics_hourly
WHERE country = {{ String(country, required=True) }}
  AND hour BETWEEN toStartOfHour({{ DateTime(from_date, 'now() - INTERVAL 90 DAY') }})
              AND toStartOfHour({{ DateTime(to_date,   'now()') }})
```

**Impacto cuantitativo**:

- Sin MV: query escanea ~10M filas → ~500 ms de CPU.
- Con MV: query escanea ~10K filas pre-agregadas → ~10 ms.
- **Mismo hardware sirve ~50× más QPS.** En el plan Developer, eso es la
  diferencia entre "se cae con 2 dashboards" y "aguanta producción real".

> **Por qué `pipe_dedup` y no `ecommerce_events_raw` como source de la MV**:
> si la MV leyera de la raw, los duplicados pre-merge se contarían en los
> agregados → métricas infladas que nunca se corrigen (la MV es append-only).
> Leer de `pipe_dedup` garantiza que cada `event_id` cuenta exactamente una vez
> en los estados.

### 4.2 CDN delante de los endpoints

Las métricas de dashboard rara vez necesitan datos al segundo. Si toleramos
60 s de staleness, un CDN con `Cache-Control: s-maxage=60` cachea las
respuestas por **combinación única de parámetros** (URL completa).

Cuenta servilleta:

- 10 países activos × 1 dashboard que refresca cada 10 s = 1 QPS por país = 10
  QPS sostenidas contra Tinybird.
- Con CDN: el primer request de cada país en cada ventana de 60 s va a
  Tinybird, los siguientes 5 vienen del CDN. **~0.17 QPS reales.**
- **Multiplicador efectivo: ~50×, a coste casi cero** (el CDN cobra céntimos
  por millones de requests).

> **Requisito para que esto funcione**: las queries deben ser deterministas.
> Si una respuesta cambia entre llamadas con los mismos parámetros, el CDN
> sirve datos inconsistentes. Por eso `ORDER BY` siempre tiene tie-breaker
> determinista (sección 2.3).

### 4.3 TTL en la tabla raw

```
TTL timestamp + INTERVAL 90 DAY DELETE
```

ClickHouse aplica TTLs durante los merges: las filas con `timestamp` >90 días
se eliminan físicamente.

**Por qué 90 días y no más**:

- Sin TTL: a 1M eventos/día × 200 bytes ≈ 200 MB/día → 25 GB en ~125 días. El
  plan se llena en 4 meses.
- Con TTL a 90 días: el storage queda *acotado por construcción*.
- El histórico largo no se pierde: vive en la **MV agregada**, que pesa ~1000×
  menos (una fila por país·hora frente a una por evento) y se conserva
  indefinidamente sin TTL.

Es el mismo patrón que **hot/warm storage**: detalle reciente vs. resumen
histórico, en capas distintas optimizadas para casos distintos.

### 4.4 Ingesta y tokens

- **Events API en modo NDJSON**: un POST con N eventos separados por newline.
  Tinybird los batchea internamente; el cliente no necesita acumular ni
  preocuparse de tamaños. Soporta miles de eventos/segundo por token.
- **Tokens separados por rol** (mezcla de static tokens y JWT, según el
  consumidor):
  - `ingest_*` — **static token**. Solo `INSERT` en `ecommerce_events_raw`.
    Uno por productor (servidor backend, worker, etc.).
  - `read_metrics_*`, `read_top_*` — **JWT firmado por el backend**, con
    `fixed_params` que imponen `country` / `tenant_id` desde la firma. Lo
    consume el frontend; expira en ~15 min por sesión.
  - `admin_*` — **static token**. Para deploys/CI; nunca embebido en
    clientes.
  La separación static vs JWT no es accidental: los productores son entornos
  controlados (servidor) donde un token largo está OK; el cliente público
  (frontend, móvil) **no debe** llevar tokens estáticos porque cualquier
  filtración expone datos cross-tenant hasta que se detecte y revoque
  manualmente. El JWT con `fixed_params` cierra ese vector porque el cliente
  no puede modificar los parámetros impuestos por la firma, y la expiración
  corta limita la ventana de daño. Racional completo (matriz de tokens,
  rotación, amenazas que cierra cada tipo) en `secure-by-design.md` §5.
- **Múltiples productores concurrentes**: la dedup por `ReplacingMergeTree`
  absorbe reintentos sin problema. Esto significa que los productores pueden
  reintentar agresivamente ante errores de red sin generar incidencias de
  doble conteo.

---

## Resumen de decisiones y por qué

| Decisión | Alternativa rechazada | Razón principal |
|---|---|---|
| Una sola Data Source | Una tabla por `event_type` | Conversion rate cruza tipos; LowCardinality hace el filtro gratis |
| `ReplacingMergeTree(ingested_at)` | `MergeTree` + dedup app-side | Dedup física en background, sin lógica de aplicación |
| `ingested_at` como versión | `timestamp` | Cliente no manipulable + monotónico con la llegada |
| Sorting key `(country, event_type, timestamp, event_id)` | Otros órdenes | Se filtra siempre por país; `event_id` final cierra dedup |
| Pipe `pipe_dedup` intermedio | Leer raw directamente | Cubre la ventana eventual de merge → métricas correctas siempre |
| MV con `*State`/`*Merge` | Pre-agregados con `SUM` simple | Único modo correcto de pre-agregar `uniq()` |
| CDN con `s-maxage=60` | Sin caching | 50× QPS efectivas a coste despreciable |
| TTL 90 días en raw + MV indefinida | Mantener todo en raw | 25 GB del plan no aguantan; histórico vive en agregados |
| Tokens por rol | Token único | Revocación quirúrgica, audit, rate-limit por productor |

---

## Archivos del proyecto

| Archivo | Rol |
|---|---|
| `processor.py` | Parte 1 — validación y dedup local |
| `metrics.py` | Parte 2 — cálculo de métricas |
| `api.py` | Parte 3 — `get_metrics(...)` orquestador |
| `server.py` | Parte 3 (extra) — wrapper HTTP sin framework |
| `design.md` | Parte 4 — este documento, respuesta arquitectónica |
| `secure-by-design.md` | Parte 4 (anexo) — threat model STRIDE y observabilidad |

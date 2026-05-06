# Secure by Design — Threat Model y Observabilidad

> Anexo de seguridad al [`design.md`](./design.md). Aquí se desarrolla el threat model
> STRIDE que justifica las decisiones arquitectónicas, la matriz de tokens y la estrategia
> de detección con SIEM. El diseño técnico vive en `design.md`; este documento explica el
> *por qué* desde la perspectiva de seguridad y propone la capa de detección y respuesta.

---

## 0. ¿Qué es STRIDE y por qué empezar por aquí?

**STRIDE** es una metodología de modelado de amenazas creada por Microsoft. Las siglas
representan seis familias de ataques:

| Letra | Familia | Pregunta que responde |
|---|---|---|
| **S** | Spoofing (suplantación) | ¿Puede alguien hacerse pasar por otro usuario o servicio? |
| **T** | Tampering (manipulación) | ¿Puede alguien modificar datos en tránsito o en reposo? |
| **R** | Repudiation (repudio) | ¿Puede alguien negar haber hecho una acción que sí hizo? |
| **I** | Information Disclosure | ¿Puede alguien ver datos a los que no tiene derecho? |
| **D** | Denial of Service | ¿Puede alguien dejar el sistema fuera de servicio? |
| **E** | Elevation of Privilege | ¿Puede alguien obtener permisos que no debería tener? |

### Por qué *secure by design* y no *secure as patch*

Si diseñamos primero el schema y los pipes, terminamos parchando seguridad al final
(autenticación añadida, rate limit añadido, validaciones añadidas). Si en cambio listamos
primero las amenazas, **el schema mismo cambia**: por ejemplo, decidimos que el evento debe
llevar `ingested_at` y `source_token` para poder auditar (Repudiation), o que `user_id`
debe llegar ya hasheado (Information Disclosure). No son decisiones bolt-on: son
decisiones de modelado que se reflejan en `design.md`.

### Activos a proteger

- **Stream de eventos** (`ecommerce_events_raw`): la fuente de verdad. Si se corrompe, las
  métricas mienten y las decisiones de negocio basadas en ellas también.
- **Endpoints de métricas** (`pipe_metrics`, `pipe_top_products`): la cara pública. Su
  disponibilidad es lo que el cliente percibe.
- **Tokens de Tinybird**: las llaves del reino. Un token admin filtrado = workspace
  comprometido.

### Actores y sus capacidades

- **Cliente público** (frontend de la app): consume métricas con un JWT firmado por
  nuestro backend. No es de confianza por defecto.
- **Ingester de backend**: servicio interno que empuja eventos a Tinybird. Confiable, pero
  su token podría filtrarse.
- **Atacante externo**: sin credenciales legítimas, busca tokens filtrados, hace fuzzing
  de URLs, prueba inyecciones.
- **Operador interno**: dev con acceso al workspace. Confiable pero no infalible.

### Tabla de amenazas

| ID | Categoría | Amenaza concreta | Impacto | Sección |
|---|---|---|---|---|
| S-1 | Spoofing | Token de ingestión filtrado → atacante envía eventos falsos | Métricas envenenadas, fraude de `conversion_rate` | §1, §5 |
| S-2 | Spoofing | Cliente del tenant A manipula la URL para pasar `country=B` | Fuga de métricas entre tenants | §3 |
| T-1 | Tampering | Reenvío de `evt_001` con `price=99999` para inflar revenue | Top products / revenue corruptos | §1, §4 |
| T-2 | Tampering | Inyección SQL vía `country` o `from_date` | Lectura/escritura arbitraria sobre ClickHouse | §3 |
| R-1 | Repudiation | Productor afirma "yo no envié ese evento" | Imposibilidad de auditar fraude | §1 |
| I-1 | Info Disclosure | Endpoint sin filtro estricto deja ver datos globales | Fuga de mercados/clientes | §3 |
| I-2 | Info Disclosure | `user_id` viaja en claro y aparece en logs | Brecha PII / GDPR | §1 |
| D-1 | DoS | QPS alto con `from_date='1970-01-01'` (full scan) | Saturar 55 QPS, downtime | §1, §3, §6 |
| D-2 | DoS | Flood de eventos llena los 25 GB del plan | Quedarse sin ingesta | §6 |
| E-1 | Elevation | Token de read se reutiliza para escribir; admin filtrado | Compromiso total del workspace | §5 |

Las secciones siguientes desarrollan las mitigaciones por capa.

---

## 1. Mitigaciones en el modelado (cierra: S-1, T-1, R-1, I-2, D-1)

El schema en `design.md §1` incorpora las siguientes decisiones por motivos de seguridad:

### 1.1 `ReplacingMergeTree(ingested_at)` — versión controlada por el servidor

Si usáramos `timestamp` como columna de versión, un atacante que reenvíe `evt_001` con un
`timestamp` posterior y `price=99999` ganaría — el motor sobrescribiría el evento legítimo
con la versión adulterada.

`ingested_at` lo pone Tinybird (`DEFAULT now()`). El cliente no puede manipularlo. Esto es
el primer pilar contra **T-1**.

> **Sutileza importante:** `ReplacingMergeTree` mantiene la fila con **mayor** valor en la
> columna de versión (la más reciente). Pero las queries leen vía `pipe_dedup` con
> `argMin(..., ingested_at)`, que se queda con la **menor** — la primera versión recibida,
> es decir, la legítima. La inversión es deliberada: el motor compacta storage; las
> queries leen la versión defendible. Ver §4 para el escenario completo.

### 1.2 `user_id` hasheado en origen — PII fuera del sistema

Regla de oro de PII: el dato sensible no entra al sistema. Si Tinybird recibe `user_id`
en claro, ese dato aparece en logs internos, backups y exports del workspace. El ingester
aplica `SHA256(user_id || pepper)` antes de enviar.

Trade-off aceptado: perdemos la capacidad de hacer joins inversos hacia el sistema fuente
desde Tinybird. Para métricas agregadas no es relevante; para atribución por usuario, eso
vive en otro sistema con controles PII propios.

### 1.3 `ingested_at` y `source_token` — trazabilidad para Repudiation

Si descubrimos métricas raras y queremos saber "¿qué token insertó esto y cuándo?", sin
estas columnas estamos a ciegas. Con ellas podemos:

- Detectar tokens comprometidos (volumen anómalo).
- Hacer rollback selectivo (`DELETE WHERE source_token = 'compromised_xxx'`).
- Auditar SLA de ingesta (`ingested_at - timestamp` = lag end-to-end).
- Alimentar reglas de SIEM (ver §6).

### 1.4 Particionado y sorting key — defensa contra DoS

`PARTITION BY toYYYYMM(timestamp)` permite *partition pruning*: una query con rango de
fechas lee solo las particiones que tocan el rango. Combinado con el bound de 90 días en
los endpoints (§3), un atacante que pase `from_date='1970-01-01'` solo logra leer ~3
particiones, no toda la historia.

`ORDER BY (country, event_type, timestamp, event_id)` alinea el orden físico con los
filtros de los endpoints públicos, reduciendo las filas escaneadas por query y por tanto
las vCPUs consumidas a 55 QPS.

---

## 2. Pipeline de ingestión — defensa en profundidad (cierra: S-1, T-1)

| Capa | Mecanismo | Si esta capa falla... |
|---|---|---|
| 1. Cliente | `validate_event` (Parte 1) | ...los eventos malos llegan a Tinybird |
| 2. Transporte | HTTPS + token write-only | ...cualquiera puede ingestar |
| 3. Motor | `ReplacingMergeTree(ingested_at)` | ...duplicados visibles hasta el siguiente merge |
| 4. Query | `pipe_dedup` con `argMin` | ...métricas con doble-conteo durante la ventana de merge |

La defensa en profundidad importa porque cada capa tiene fallos distintos. Si el atacante
evade la capa 1 (manda directamente a la Events API), la capa 2 lo bloquea por falta de
token. Si compromete un token (capa 2), las capas 3 y 4 limitan el daño porque la primera
versión gana. Si las capas 3+4 fallan, los logs de §1.3 permiten forense.

---

## 3. Endpoints públicos — la superficie de ataque (cierra: S-2, T-2, I-1, D-1)

Los endpoints `pipe_metrics` y `pipe_top_products` (definidos en `design.md §2`) son la
cara visible al mundo. Tres mecanismos de defensa los protegen.

### 3.1 JWT con `fixed_params` — anti S-2

**Problema.** Un cliente legítimo del tenant A no debe poder ver datos del tenant B, ni
del país C si solo tiene acceso a D. Si `country` es parámetro libre, el cliente lo
manipula.

**Solución.** Tinybird soporta JWTs firmados con `fixed_params`: parámetros que el JWT
impone y que el cliente **no puede sobrescribir** desde la URL. Flujo:

1. El frontend pide al backend un JWT.
2. El backend firma con `fixed_params: { country: "CR", tenant_id: "abc" }`, tomando los
   valores de la sesión autenticada (no del request del cliente).
3. El frontend llama a Tinybird con ese JWT.
4. Tinybird inyecta `country=CR` y rechaza cualquier intento de pasar otro valor.

La autorización vive en el backend (que sabe quién es el usuario); la enforcement vive en
el edge de Tinybird (que rechaza manipulaciones). El cliente nunca puede mentir.

### 3.2 Placeholders tipados — anti T-2

`{{ String(country, required=True) }}` y `{{ DateTime(from_date) }}` no concatenan SQL.
Tinybird parsea y valida tipos antes de ejecutar. Imposible inyectar `'; DROP TABLE; --`.
`required=True` además hace que el endpoint falle con 400 si el parámetro falta.

### 3.3 Bound de 90 días — anti D-1

Aunque el cliente legítimo nunca pase un rango raro, un atacante sí. Forzamos
`AND timestamp >= now() - INTERVAL 90 DAY` **dentro** de la query (no opcional). Aunque
pase `from_date='1970-01-01'`, el plan corta en 90 días → como máximo 3-4 particiones
leídas, costo acotado.

`LIMIT least({{ Int32(limit, 10) }}, 100)` en `pipe_top_products` cumple lo mismo para el
tamaño del resultset.

---

## 4. Escenario completo de Tampering (T-1)

Imaginemos:

> Un atacante obtiene un token de write filtrado (logs, dump de memoria). Reenvía
> `evt_001` con `price=99999` para inflar el revenue del producto `p_10`.

Flujo defensivo:

1. **El reenvío llega.** Token válido → inserción aceptada. Coexisten dos filas con mismo
   `event_id`:
   - Original: `price=49.99`, `ingested_at=T0`
   - Reenvío: `price=99999`, `ingested_at=T1`, con T1 > T0.
2. **El motor** `ReplacingMergeTree(ingested_at)` mantiene la fila con mayor
   `ingested_at` (T1, la adulterada) durante el merge. Esto, por sí solo, sería un
   problema.
3. **Pero las queries leen vía `pipe_dedup`** con `argMin(..., ingested_at)`, que se queda
   con la **menor** (T0, la legítima). El motor compacta storage; las queries leen la
   versión defendible. **El reenvío no gana las métricas.**
4. **Auditoría.** La fila adulterada tiene `source_token = 'token_xyz'` y un
   `ingested_at` muy posterior al `timestamp` original. Una MV `mv_token_anomalies`
   detecta el patrón:

   ```sql
   SELECT source_token, count() AS late_inserts
   FROM ecommerce_events_raw
   WHERE ingested_at - timestamp > INTERVAL 1 HOUR
   GROUP BY source_token
   ```

   Un token que ingesta eventos con lag anómalo es sospechoso → alerta a SIEM (ver §6).
5. **Revocación.** Identificado el token, se revoca. Inserciones futuras → 401.
6. **Limpieza.** `DELETE FROM ecommerce_events_raw WHERE source_token = 'token_xyz'`
   (Tinybird soporta mutaciones asincrónicas).

> **Punto a defender en una entrevista:** la decisión clave no es "uso
> `ReplacingMergeTree`". Es **"uso `ingested_at` como versión y leo siempre por
> `pipe_dedup` con `argMin`"**. Esa inversión motor/query es lo que neutraliza T-1.

---

## 5. Gestión de tokens y permisos (cierra: E-1, S-1)

La trampa común es tener un solo token "para todo". Si se filtra, se pierde todo. Regla:
**un token por rol, con el mínimo scope que necesite**. Tinybird ofrece dos mecanismos
distintos, y la elección entre ambos es lo primero que hay que justificar.

### 5.1 Static Tokens vs JWT — qué son y cuándo usar cada uno

Tinybird soporta dos formas de autenticación. La diferencia clave es **dónde vive la
confianza** y **cuánto dura**.

**Static Tokens** son tokens persistentes creados en el panel de Tinybird y almacenados
en su backend. Cada uno tiene un scope fijo (read/append/admin sobre recursos concretos)
definido al crearlo. Cuando llega un request, Tinybird valida el token contra su DB.

**JSON Web Tokens (JWT)** son tokens firmados por ti con un signing key generado en
Tinybird. **Tinybird no los almacena**; verifica la firma en cada request. El JWT lleva
claims (`expires_at`, `scopes`, `fixed_params`) que tú decides al firmar.

| Aspecto | Static Token | JWT |
|---|---|---|
| Quién lo emite | Tinybird (al crearlo) | Tu backend (lo firma) |
| Dónde se almacena | DB de Tinybird | En ningún lado (stateless) |
| Vida útil | Indefinida hasta revocar | Corta (`expires_at`, minutos/horas) |
| Scope | Fijo al crearlo | Dinámico por request |
| Multi-tenant / row-level security | Imposible sin proxy | Nativo vía `fixed_params` |
| Revocación | Borrarlo en Tinybird | Esperar a que expire |
| Si se filtra | Acceso indefinido hasta detección | Caduca en minutos |
| Quién lo usa | Servicios backend (ingester, CI) | Frontends, apps multi-usuario |

#### Por qué los JWT son cruciales para este threat model

Tres amenazas del §0 se cierran **solo** con JWT, no con static tokens:

- **S-2 (cross-tenant)** — `fixed_params` impone `country` desde el JWT firmado por el
  backend. Con static tokens habría que poner un proxy intermedio que filtre por usuario,
  añadiendo un punto más de fallo.
- **E-1 (token filtrado)** — si un JWT se filtra, expira en 15 minutos. Si un static
  token se filtra, el atacante tiene acceso hasta que tú lo detectes y revoques (puede
  ser horas o días).
- **R-1 (auditoría)** — cada JWT lleva claims propios (`user_id`, `session_id`); los logs
  de `pipe_stats_rt` muestran `token_name` que para JWTs puede ser único por sesión →
  trazabilidad fina por usuario.

#### Regla práctica

> **Backend → Tinybird: static token.**
> **Cliente público → Tinybird: JWT.**

Si te encuentras pasando un static token al frontend o al cliente, es siempre un bug de
seguridad: el secret quedará expuesto en DevTools, network tab o código JS minificado.

### 5.2 Matriz de tokens del sistema

| Token | Tipo | Scope | Quién lo usa | Rotación |
|---|---|---|---|---|
| `admin_*` | Static | Workspace completo | Solo CI/CD para deploy | Manual, en Vault |
| `ingest_*` | Static | `APPEND` a `ecommerce_events_raw` | Backend ingester | Mensual |
| `read_metrics_*` | **JWT** | `READ` a `pipe_metrics` con `fixed_params: { country, tenant_id }` | Frontend (firmado por backend) | Por sesión (`expires_at: +15min`) |
| `read_top_*` | **JWT** | Análogo a `read_metrics_*` | Frontend | Por sesión |

### 5.3 Reglas operativas

- Ningún token combina read y write.
- Los JWTs de cliente se firman **en el backend**, inyectando `country` y `tenant_id`
  desde la sesión autenticada — nunca desde un parámetro del request del cliente.
- `admin_*` jamás sale del CI. Desarrollo local usa `ingest_*` apuntando a un workspace
  `dev` separado de producción.
- Rotación automática mensual del `ingest_*` con periodo de gracia para evitar downtime.
- El signing key de los JWTs se rota cada 90 días; los JWTs viejos se invalidan al expirar
  naturalmente (no hace falta revocarlos).

---

## 6. Observabilidad y detección con SIEM (cierra el ciclo de respuesta)

Las secciones anteriores **previenen**; esta sección **detecta y responde**. Tinybird
expone tres Service Data Sources que alimentan al SIEM (Splunk, Elastic, Sentinel,
Chronicle):

| Service Data Source | Granularidad | Campos clave |
|---|---|---|
| `tinybird.pipe_stats_rt` | 1 fila por request a endpoint | `pipe_name`, `token_name`, `status_code`, `duration`, `read_bytes`, `read_rows`, `parameters`, `user_agent`, `request_ip` |
| `tinybird.datasources_ops_log` | 1 fila por operación de ingesta | `datasource_name`, `event_type`, `rows`, `bytes`, `result`, `error`, `Options.*` |
| `tinybird.endpoint_errors` | 1 fila por error 4xx/5xx | `pipe_name`, `error`, `status_code`, `parameters`, `token_name` |

### 6.1 Mapeo de amenazas a reglas SIEM

| Amenaza | Señal | Fuente | Regla |
|---|---|---|---|
| S-1 token filtrado | Token ingestando desde IP/UA inusual | `datasources_ops_log` | `event_type='append'` y `request_ip` no en allowlist → **High** |
| S-1 abuso de token | Volumen anómalo de inserción | `datasources_ops_log` | `rows` por `token_name` y hora > 5σ del baseline 30d → **Medium** |
| T-1 tampering | `ingested_at - timestamp > 1h` | `ecommerce_events_raw` (MV `mv_token_anomalies`) | Lag anómalo por token → **High** |
| T-2 SQLi probing | Errores con patrones sospechosos | `endpoint_errors` | `error` contiene `Cannot parse`/`Syntax error` y `parameters` matchea regex `(--|;|union|select)` → **High** |
| I-1 cross-tenant | JWT pidiendo `country` distinto al fixed_param | `endpoint_errors` | `status_code=403` y `error` contiene `fixed_param` → **Critical** |
| D-1 scan abuse | Queries con `read_bytes` o `duration` muy altos | `pipe_stats_rt` | `read_bytes > 1GB` o `duration > 5s`, agregado por token → **Medium** |
| D-1 rate abuse | QPS por token > umbral | `pipe_stats_rt` | `count() group by token, minute` > 600 → **Medium** |
| D-2 flood | Bytes/segundo sostenidos altos | `datasources_ops_log` | `sum(bytes) by minute` > 80% capacidad → **High** |
| E-1 admin abuse | `admin_*` desde IP no-CI | ambas | `token_name LIKE 'admin_%'` y `request_ip` no es CI → **Critical** |

### 6.2 Pipeline hacia el SIEM

**Opción A — Pull periódico** (simple, recomendada para empezar):

Un pipe normaliza los tres logs a un formato común (CEF o ECS) y se publica como
endpoint. El SIEM hace `GET ?from_date={{last_run}}` cada minuto.

```sql
NODE pipe_calls
SQL >
  %
  SELECT
    start_datetime AS ts,
    'tinybird.pipe_call' AS event_type,
    pipe_name AS resource,
    token_name AS principal,
    status_code,
    duration,
    read_bytes,
    parameters,
    request_ip AS src_ip,
    user_agent
  FROM tinybird.pipe_stats_rt
  WHERE start_datetime >= {{ DateTime(from_date, 'now() - INTERVAL 5 MINUTE') }}

NODE ds_ops
SQL >
  SELECT
    timestamp AS ts,
    'tinybird.ds_op' AS event_type,
    datasource_name AS resource,
    user_id AS principal,
    if(result='ok', 200, 500) AS status_code,
    0 AS duration,
    bytes AS read_bytes,
    Options.Values[indexOf(Options.Names,'source')] AS parameters,
    '' AS src_ip,
    '' AS user_agent
  FROM tinybird.datasources_ops_log
  WHERE timestamp >= {{ DateTime(from_date, 'now() - INTERVAL 5 MINUTE') }}

NODE merged
SQL >
  SELECT * FROM pipe_calls UNION ALL SELECT * FROM ds_ops
  ORDER BY ts DESC
```

El SIEM consume el endpoint `pipe_security_events.ndjson` con un token de **read-only**
sobre ese pipe — manteniendo la matriz de tokens del §5.

**Opción B — Push directo** vía Sink (S3/GCS/Kafka). Útil si el SIEM ya tiene conector S3
(Splunk, Sentinel via Log Analytics). Más infra, menos latencia.

### 6.3 Reglas de correlación (multi-fuente)

Estas son las que más valor dan en un SIEM porque cruzan logs:

1. **"Token nuevo + ingestando + IP no vista"** — `datasources_ops_log` con `token_name`
   cuya primera aparición en `pipe_stats_rt` es < 24h y `request_ip` no en allowlist.
   Indicador de credencial recién filtrada.
2. **"403 cross-tenant + mismo IP que tuvo 200s"** — `endpoint_errors` con 403 cuyo
   `request_ip` también tiene 200s en `pipe_stats_rt`. Indica probing autorizado: usuario
   legítimo intentando escalar.
3. **"Spike `read_bytes` precedido de errores de parseo"** — atacante probando inyección
   en `from_date` (errores) y, al lograr una variante válida, fuerza un full scan.
   Detección por secuencia temporal.
4. **"`endpoint_errors` con `parameters` que contienen `'`, `--`, `/*`"** — fingerprint
   de SQLi probing aunque Tinybird lo bloquee con tipado.

### 6.4 Playbook de respuesta resumido

| Alerta | Acción inmediata | Acción de seguimiento |
|---|---|---|
| S-1 confirmado | Revocar `ingest_*` afectado | `DELETE WHERE source_token=...`, rotar pepper |
| T-1 confirmado | Revocar token, congelar Materialized Views | Forense por `source_token`, comunicar al stakeholder |
| T-2 / I-1 confirmado | Revocar JWT, invalidar sesión del usuario | Auditar otros endpoints accedidos por la IP |
| D-1 sostenido | Activar rate-limit agresivo en proxy | Identificar token y comunicar al cliente |
| E-1 admin abuse | Rotar `admin_*` y forzar MFA en CI | Audit log completo de cambios en pipes/datasources |

---

## 7. Cobertura y riesgos residuales

| Amenaza | Estado | Sección |
|---|---|---|
| S-1 — Spoof ingester | Mitigada + detectada | §1.3, §5, §6 |
| S-2 — Spoof tenant | Mitigada | §3.1 (JWT `fixed_params`) |
| T-1 — Reenvío con tampering | Mitigada + detectada | §1.1, §4, §6 |
| T-2 — SQL injection | Mitigada + detectada | §3.2, §6 |
| R-1 — Repudio | Mitigada | §1.3 |
| I-1 — Cross-tenant disclosure | Mitigada + detectada | §3.1, §6 |
| I-2 — PII leak | Mitigada | §1.2 |
| D-1 — DoS por scan amplio | Mitigada + detectada | §1.4, §3.3, §6 |
| D-2 — DoS por flood storage | Mitigada + detectada | `design.md §4.3`, §6 |
| E-1 — Token elevation | Mitigada + detectada | §5, §6 |

### Riesgos residuales aceptados explícitamente

- **Lectura de cache stale ≤ 60s** (consecuencia del CDN). Aceptable para dashboards
  analíticos; no aceptable para flujos transaccionales (no aplican aquí).
- **Insider con `admin_*`**. Un dev con permisos legítimos puede borrar la Data Source.
  Mitigación organizacional (RBAC en CI, MFA, audit log) fuera del diseño técnico.
- **DoS volumétrico antes del CDN**. Depende de la capacidad del CDN, no de Tinybird.
- **Compromiso de la cadena de build del ingester**. Si el código del ingester se
  compromete, hashing y validación se evaden. Mitigación: supply chain hygiene (SBOM,
  signed artifacts), fuera de este documento.

---

## Apéndice — Defendiendo la solución

La nota del PDF dice: *"Se permite uso de IA, pero deberá defender la solución."* Las
preguntas probables y respuestas concisas:

- **"¿Por qué `ReplacingMergeTree(ingested_at)` y no `(timestamp)`?"** Porque `timestamp`
  lo controla el cliente y un atacante puede manipularlo. `ingested_at` lo pone Tinybird.
- **"¿Por qué leer del pipe `pipe_dedup` con `argMin` si el motor ya deduplica?"** Porque
  el merge del motor es eventual y guarda la fila con mayor `ingested_at` (la más
  reciente). `argMin` invierte ese criterio en lectura: gana la primera versión recibida,
  la legítima. El motor compacta; el pipe defiende.
- **"¿Por qué `country` con `fixed_params` y no como parámetro libre?"** Porque si el
  cliente puede pasarlo, puede leer datos cross-tenant. El JWT firmado por el backend es
  la única fuente confiable de qué `country` puede ver cada cliente.
- **"¿No es exagerado para una prueba?"** STRIDE no añade código; añade *justificación*.
  Las decisiones (`ingested_at`, JWT, MV, TTL) son las que cualquier diseño serio en
  producción tomaría — solo están explicadas. Defender el *por qué* es lo que diferencia
  un diseño aceptable de uno robusto.

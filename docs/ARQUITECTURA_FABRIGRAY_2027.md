# FabriGray 2027 — Reorganización empresarial y sistema integral de control operativo

**Fase 0 — Auditoría, diagnóstico y arquitectura**
Base auditada: `origin/feature/employee-ui` = `30d9e89` (verificado contra el remoto el 11-12-2026).
Rama de trabajo: `feature/centro-control-operativo` (worktree `~/fabrigray/worktrees/fabergray_erp-operaciones`), creada desde `30d9e89`. Sin publicar.

---

## 1. Estado real de Git y trabajos pendientes

| Trabajo | Dónde está | Estado | Riesgo de integración |
|---|---|---|---|
| Base publicada | `origin/feature/employee-ui` `30d9e89` | Publicado | — |
| **Compras Fase 2** (pantalla del comprador, Compra Faltante, Recibo de Compra) | worktree `fabergray_erp-compras`, rama `feature/centro-faltantes-compras`, commit `b89191b` | Commit local **no publicado**, construido sobre `652558d` (anterior a Líquidos/Varios, reposición, Producción, facturación masiva y valoración) | Alto: base antigua; toca `compras_faltantes_service.py`, `hoja_de_compras*`, `hooks.py`, workspace y `test_regression.py`, que cambiaron después |
| **Compras Fase 3** (recepción de compras, Recepción de Compra, Incidencia de Compra) | Mismo worktree, **sin commit** (13 archivos modificados + 10 nuevos, incluido un `_tmp_install_f3.py` temporal) | Trabajo en curso | Alto: sin commit; depende de Fase 2 |
| **Cartera Fase B** (recibos, pagos masivos) | Árbol principal `apps/fabergray_erp`, **sin commit** sobre `4746e12` (15 archivos modificados + 5 nuevos) | Trabajo en curso | Medio: base `4746e12` es anterior a `30d9e89`; toca `hooks.py`, `cartera*` |
| stash@{0} | Árbol principal | "backup antes de separar backfill (INVENTARIO-OUT-01)" | No tocar |
| Otras ramas locales (`bodega-optimizacion`, `produccion-solicitudes`, `bodega-reposicion`, `facturacion-masiva`, `fix/bodega-valoracion`) | Worktrees | Ya contenidas en `30d9e89` | Ninguno |
| `bodega-faltantes-tabs` | Worktree | 10 archivos sin commit, ya superados por `f658b20` (Producción) | Ninguno (residuo; no se toca) |

Nada de lo anterior fue modificado. La Fase 1 vive en una rama propia y no toca ningún archivo de Compras ni de Cartera.

**Propuesta de integración (requiere aprobación, no ejecutada):**
1. Cartera Fase B: commit en su propia rama sobre `30d9e89` (rebase de los 20 archivos), pruebas de Cartera, publicación independiente.
2. Compras Fases 2 y 3: rebase de `b89191b` sobre `30d9e89` en una rama nueva; resolver conflictos en `compras_faltantes_service.py`, `hoja_de_compras*`, `hooks.py`, workspace; eliminar `_tmp_install_f3.py`; commit de Fase 3; correr las suites de Compras.
3. Recién entonces la Fase 3 de este proyecto (comprador) parte de ese código: **no se reconstruye** la pantalla del comprador ni la recepción.

---

## 2. Inventario del sistema existente

**DocTypes propios (25):** Cartera Lote/Línea, Cartera Obligación, Cartera Pago, Completado Masivo Bodega/Pedido, Compra Bodega, Entrega Masiva/Pedido, Fabrigray Bodega Settings, Facturación Masiva/Pedido, Gestión Faltante, Hoja de Compras/Línea, Recorrido, Recorrido Parada, Registro Costo Valoración, Registro de Fabricación/Línea, Reporte de Faltante, Sobre Técnico/Documento/Revisión.

**Páginas (15):** almacenes, bodega, cartera, centro_faltantes, clientes, compras_faltantes, cotizaciones, facturacion, inventario, jefe_de_bodega, jefe_pick_lists, produccion, recorridos, reporte_faltantes, ventas.

**APIs (18 módulos, ~18 000 líneas)** y servicios en `fulfillment/` (motor, analizador, pick list, faltantes, salidas de inventario, valoración, cancelación, modificación, remanentes, facturación con faltantes).

**Roles:** Bodega, Jefe de Bodega, Vendedora, Facturación, Facturación Masiva, Gestión de Clientes, Recorrido, Cartera, Producción, Jefe de Producción, Comprador.

**Campos personalizados relevantes:** Sales Order (`fg_observations`, `fg_cancellation_*`), Pick List (17: inicio de alistamiento, estado y datos de facturación, autorización de facturación con faltantes, validación automática, lote masivo), Pick List Item (6, verificación y precio de factura).

**Aislamiento por empresa:** `permission_conditions._allowed_companies()` (User Permission "Company", System Manager sin restricción, falla cerrada).

## 3. Diagnóstico del flujo actual

```mermaid
flowchart LR
  V[Ventas<br/>Sales Order] -->|on_submit: motor| PL[Pick List borrador]
  PL --> B{Bodega}
  B -->|inicia| EA[En alistamiento<br/>fg_started_by]
  EA -->|reporta| RF[Reporte de Faltante]
  RF --> GF[Gestión Faltante]
  GF -->|compra| HC[Hoja de Compras] --> PR[Purchase Receipt]
  GF -->|fabricación| PRD[Producción<br/>Registro de Fabricación + Sobre Técnico]
  EA -->|COMPLETAR PEDIDO<br/>individual / masivo| SUB[Pick List enviado<br/>+ salida de inventario]
  SUB --> F[Facturación / Facturación masiva<br/>fg_invoicing_status = Facturado]
  RF -.->|autorización Jefe| FCF[Facturación con faltantes<br/>borrador facturado]
  F --> R[Recorridos<br/>Recorrido + Parada]
  R -->|Entregado / No Entregado| C[Cartera<br/>Obligación + Pago]
  F -.-> EM[Entrega masiva]
```

**Hallazgos del diagnóstico (verificados en código y datos locales):**

1. **No existe fecha comprometida.** `Sales Order.delivery_date` la llena Ventas automáticamente con hoy + 7 días (`api/ventas.py`, `DEFAULT_DELIVERY_LEAD_DAYS = 7`) solo para satisfacer la validación nativa de ERPNext. Los 6 678 pedidos locales tienen esa fecha técnica: **no se puede reutilizar como compromiso** sin inventar fechas.
2. **El estado del pedido no existe como dato único.** Cada módulo mira su propio documento: Bodega por cubetas del Pick List (`pendientes / en_alistamiento / con_faltantes / listos`), Facturación por `fg_invoicing_status`, Recorridos por `Recorrido Parada.status`, Cartera por obligaciones. Gerencia no tiene una vista transversal.
3. **Un pedido comercial no es un solo documento.** Las enmiendas crean `PEDIDO-N-1`, `PEDIDO-N-2` (la identidad comercial es la raíz, `sales_order_naming.root_commercial_name()`), y un pedido puede tener varios Pick Lists (remanentes, separación). Contar Pick Lists o Sales Orders sin agrupar duplicaría pedidos.
4. **Faltantes y producción no son etapas lineales.** Un Pick List en borrador puede estar **facturado con faltantes**, y un Pick List completado puede conservar **filas enviadas a Producción** con su reporte abierto. Por eso "pendiente de compras" y "pendiente de producción" son condiciones, no etapas.
5. **Ventas registra `delivery_date` pero no quién promete ni por qué cambia.** No hay historial de incumplimientos ni responsable.
6. **Zona horaria:** el sitio local está configurado en `Asia/Kolkata`. Cualquier "hoy" calculado con la hora del servidor sería incorrecto para Colombia. La planificación debe calcular el día en `America/Bogota` explícitamente, **sin cambiar** la configuración del sitio (hay que verificar la de producción).
7. **No hay tiempos por etapa almacenados**, pero sí se pueden reconstruir sin inventar: creación del Pick List, `fg_started_on`, creación del reporte de faltante, creación de la salida de inventario del Pick List (6 673 de 6 678), `fg_invoiced_on`, `Recorrido.started_on`, `Recorrido Parada.delivered_on`.
8. **Capacidades operativas no existen en el sistema.** Se deben configurar; no se inventan.

## 4. Nuevo flujo (objetivo 2027)

```mermaid
flowchart LR
  subgraph Ventas
    V1[Pedido + disponibilidad real] --> V2[Fecha comprometida<br/>+ responsable]
    V2 -->|urgente| CO[Autorización del coordinador]
  end
  subgraph CCO[Centro de Control Operativo]
    K[Kanban por etapa] --- T[Tabla detallada]
    S[Semáforo + bloqueos + tiempos]
  end
  V2 --> CCO
  CCO --> BQ[Bodega: cola priorizada<br/>asignación, tiempos, verificación]
  BQ -->|faltante| AB[Abastecimiento]
  AB --> CP[Comprador: hojas, compra real,<br/>comprobantes] --> RC[Recepción física<br/>Purchase Receipt]
  AB --> PP[Plan de producción<br/>diario/semanal + calidad] --> IN[Ingreso real al inventario]
  RC --> BQ
  IN --> BQ
  BQ --> FA[Facturación priorizada<br/>meta 1 h]
  FA --> RP[Programación anticipada de rutas<br/>preliminar → autorizada]
  RP --> CK[Checklist de despacho] --> EN[Entrega con evidencia]
  EN --> CA[Cartera]
  INV[Inventario: ABC, mín/máx,<br/>conteos cíclicos] --> AB
  PD[Plan del día + cierre diario + indicadores] --- CCO
```

## 5. Modelo de etapas del Centro de Control (Fase 1)

**Unidad = pedido comercial** (raíz de la cadena de enmiendas). Cancelados excluidos. Cada pedido cae en **una sola etapa**: la del Pick List **menos avanzado** que aún no se entregó.

| # | Etapa | Regla (solo datos existentes) | Área responsable | Inicio de etapa |
|---|---|---|---|---|
| 1 | Pendiente de alistamiento | Pick List borrador sin `fg_started_by`, sin faltante abierto (o pedido sin Pick List) | Bodega | Creación del Pick List |
| 2 | En alistamiento | Borrador con `fg_started_by`, sin faltante abierto | Bodega (`fg_started_by`) | `fg_started_on` |
| 3 | Pendiente de abastecimiento | Borrador con Reporte de Faltante Abierto/En Proceso | Compras o Producción según Gestión Faltante | Primer reporte abierto |
| 4 | Pendiente de facturación | Pick List enviado, `fg_invoicing_status` ≠ Facturado | Facturación | Creación de la salida de inventario del Pick List |
| 5 | Listo para despacho | Enviado + Facturado, sin parada Entregado, no en ruta "En Ruta" | Recorridos | `fg_invoiced_on` |
| 6 | En recorrido | Parada Pendiente en un Recorrido "En Ruta" | Conductor de la ruta | `Recorrido.started_on` |
| 7 | Entregado | Todos los Pick Lists con parada Entregado | — | `delivered_on` |

**Condiciones** (pedidos únicos, pueden superponerse, no suman a las etapas): atrasado, comprometido hoy / mañana / posterior, sin programar, bloqueado, pendiente de compras, pendiente de producción, parcialmente entregado, facturado con faltantes, urgente, nuevo (creado hoy).

**Tareas** (no son pedidos): reportes de faltante abiertos, líneas y unidades faltantes.

**Bloqueos con motivo exacto:** faltante con ruta "Blocked" o motivo "Configuración incompleta"; gestión "No conseguido"; entrega fallida (`No Entregado` + motivo). Se muestra el texto real del reporte o de la parada.

**Semáforo** (independiente de los bloqueos): rojo = fecha vigente < hoy y no entregado; verde = listo para despacho o en recorrido y dentro del plazo; naranja = vigente hoy; azul = vigente mañana; gris = programado después; **SIN PROGRAMAR** = sin compromiso (nunca se le asigna fecha).

## 6. Modelo de datos

### Campos existentes reutilizados (sin cambios)
Sales Order (`name`, `amended_from`, `customer`, `owner` = vendedora, `grand_total`, `creation`, `company`, `docstatus`), Pick List (`docstatus`, `fg_started_by/on`, `fg_invoicing_status`, `fg_invoiced_on`, `fg_shortage_invoice_authorized`), Pick List Item (`sales_order`), Reporte de Faltante (`status`, `procurement_route`, `shortage_reason`, `qty_faltante`, `item_code`, `creation`), Gestión Faltante (`estado_compra`), Stock Entry (`pick_list`), Recorrido (`status`, `driver`, `vehicle`, `started_on`), Recorrido Parada (`status`, `delivered_on`, `delivery_issues`).

`Sales Order.delivery_date` **no se usa** como compromiso (es técnica, ver hallazgo 1).

### Nuevos DocTypes de la Fase 1 (los mínimos necesarios)

**Seguimiento de Pedido** (uno por pedido comercial; nombre = número comercial raíz, clave primaria única):
`commercial_name`, `sales_order` (vigente), `company`, `customer`, `customer_name`, `vendedora`, `fecha_comprometida_original` (nunca cambia), `fecha_comprometida_vigente`, `comprometido_por`, `comprometido_en`, `reprogramaciones`, `incumplido` + `fecha_primer_incumplimiento` (permanentes), `responsable`, `prioridad` (Normal/Urgente), `motivo_urgencia`, `urgencia_autorizada_por/en`, tabla `eventos`.

**Seguimiento de Pedido Evento** (tabla hija, inmutable): `tipo` (Compromiso inicial, Reprogramación, Cambio de responsable, Prioridad urgente, Prioridad normal), `fecha_anterior`, `fecha_nueva`, `motivo`, `usuario`, `registrado_en`, `estaba_atrasado`, `etapa`, `client_request_id`.

Solo el servicio puede escribirlos (token privado, como Completado Masivo y Registro Costo Valoración). Nunca se borran. Se crean **solo** cuando alguien compromete una fecha, asigna responsable o prioridad: los pedidos históricos quedan SIN PROGRAMAR.

**Configuración Operativa** (Single): zona horaria de planificación (por defecto `America/Bogota`), días de entregados visibles, capacidades diarias por área (vacías = "sin configurar"). En la Fase 7 se le agregan horarios, turnos y festivos.

**Rol nuevo:** *Coordinador de Operaciones* (sin usuarios asignados; Gerencia decide a quién).

### DocTypes previstos para fases siguientes (no creados aún)
Fase 2: Asignación/Tiempo de Alistamiento (pausas, verificación), etiqueta con QR. Fase 4: Parámetro de Reposición (mín/máx sugeridos y aprobados), Conteo Cíclico. Fase 5: Plan de Producción + líneas. Fase 6: Vehículo/capacidad (reutilizar Vehicle y Driver nativos), Checklist de Despacho, estado preliminar/autorizado de ruta. Fase 7: Cierre Diario (solo lectura de hechos).

## 7. Matriz de permisos (Fase 1)

| Acción | Coordinador de Operaciones | System Manager | Vendedora | Jefe de Bodega | Otros |
|---|---|---|---|---|---|
| Ver Centro de Control (todas las órdenes de su empresa) | Sí | Sí | No (Fase 2: "Mis pedidos", solo los suyos) | No | No |
| Comprometer fecha inicial | Sí | Sí | Sí, solo pedidos propios (servicio listo; pantalla de Ventas en Fase 2) | No | No |
| Reprogramar (motivo obligatorio) | Sí | Sí | No | No | No |
| Asignar responsable | Sí | Sí | No | No | No |
| Marcar urgente (motivo + autorización) | Sí (es la autorización) | Sí | No (solicitud en Fase 2) | No | No |
| Escribir o borrar Seguimiento por Desk/REST | No | No | No | No | No |

Todas las operaciones se validan en servidor; empresa por `_allowed_companies()`.

Permisos del DocType `Seguimiento de Pedido`: System Manager y Coordinador (leer, crear, escribir); Vendedora (crear y escribir, **sin leer**: solo puede registrar el compromiso de sus pedidos a través del servicio y no puede listar los compromisos de otras vendedoras). En todos los casos el controlador exige el token privado del servicio, así que Desk, `frappe.client` y REST no pueden crear, modificar ni borrar un seguimiento.

## 8. Riesgos

1. **Zona horaria del sitio** (`Asia/Kolkata` local). Mitigación: día de planificación calculado en `America/Bogota`; **verificar producción** antes del despliegue. No se cambia la del sitio.
2. **Ramas pendientes desactualizadas** (Compras F2/F3, Cartera B). Mitigación: integración propia antes de la Fase 3; la Fase 1 no toca esos archivos.
3. **Pedidos con varios Pick Lists o enmiendas:** se agrupan por raíz comercial; probado explícitamente.
4. **Datos de producción con filas enviadas a Producción sin facturar** (flujo pendiente). La Fase 1 lo hace visible como condición; la resolución es Fase 5 y requiere autorización (toca facturación).
5. **Rendimiento:** clasificación en memoria a partir de consultas por conjuntos (sin N+1). Se mide con 100, 500, 1 000 y 5 000 pedidos activos.
6. **Capacidades:** sin datos reales, la capacidad se muestra "sin configurar"; no se infiere.
7. **Volumen histórico:** los entregados se limitan por ventana configurable para no recorrer toda la historia.

## 9. Dependencias y orden propuesto

- La Fase 1 no depende de ninguna rama pendiente.
- **Cambio de orden propuesto:** integrar Compras F2/F3 y Cartera B **antes** de la Fase 3 (son prerrequisitos y su base se sigue alejando).
- **Adelantar a la Fase 2** el procedimiento de conteo cíclico básico: los mínimos y máximos de la Fase 4 no son confiables con inventario poco confiable.
- **Adelantar a la Fase 2 el diagnóstico (no la corrección)** del flujo de productos enviados a Producción no incluidos en la factura original: es un riesgo de integridad que afecta la "entrega parcial" del Centro. La corrección (Fase 5) necesita autorización porque toca facturación.
- La Fase 6 (rutas anticipadas) usa la fecha comprometida de la Fase 1.

## 10. Plan de migración (Fase 1)

1. `bench migrate`: crea Seguimiento de Pedido, Seguimiento de Pedido Evento, Configuración Operativa, la página Centro de Control Operativo y el rol Coordinador de Operaciones.
2. Sin backfill: ningún pedido histórico recibe fecha. Todos aparecen SIN PROGRAMAR.
3. Asignar el rol Coordinador de Operaciones (decisión de Gerencia).
4. Revisar en Configuración Operativa la zona horaria (`America/Bogota`) y, si se desea, capacidades.
5. Reversible: desactivar la página y el rol; los nuevos DocTypes no alteran documentos existentes.

## 11. Plan de pruebas (Fase 1)

- Clasificación por etapa con la cadena real (Sales Order → Pick List → Bodega → faltante → completar → facturar → ruta → entrega).
- Pedido con enmienda y con varios Pick Lists: contado una vez.
- Compromiso, reprogramación (historial e incumplimiento conservados), responsable, urgente (motivo, rol), validaciones de fechas.
- Permisos: Coordinador, System Manager, Vendedora (solo propios), Bodega (rechazado), otra empresa.
- Concurrencia: dos compromisos simultáneos sobre el mismo pedido; idempotencia por `client_request_id`.
- Zona horaria: hoy/mañana en Bogotá con sitio en otra zona.
- Volumen: 100, 500, 1 000 y 5 000 pedidos activos (tiempo de respuesta, paginación, sin límites silenciosos).
- Regresión de Ventas, Bodega, Facturación, Recorridos, Cartera y Producción.
- Navegador: Kanban, tabla, filtros, detalle, acciones, celular.

## 12. Diseño visual del Centro de Control Operativo

- Encabezado FabriGray (azul `#2B7BE4`), fecha de planificación en Bogotá y botón actualizar.
- **Fila de filtros rápidos:** buscar (pedido, cliente), fechas de creación, vendedora, responsable, etapa, prioridad, semáforo / fecha comprometida.
- **Indicadores de pedidos únicos** (tarjetas interactivas): Pendientes, Nuevos hoy, Atrasados, Hoy, Mañana, Posteriores, Sin programar, Bloqueados, Pendientes de compras, Pendientes de producción, Parcialmente entregados, Urgentes, Valor comercial activo.
- **Indicadores de tareas** (diferenciados visualmente): faltantes abiertos, productos distintos, para Compras, para Producción, bloqueados.
- **Capacidad operativa:** carga comprometida hoy frente a la capacidad configurada (o "sin configurar").
- **Vista Kanban:** una columna por etapa (1–7), contador, valor, tarjetas con semáforo, bloqueos, tiempo en la etapa, responsable; "Ver todos" abre la tabla filtrada.
- **Vista Tabla:** paginación real en servidor, orden por urgencia, columnas compactas.
- **Detalle lateral:** línea de tiempo (creación → alistamiento → faltantes → completado → facturado → ruta → entrega), compromiso con historial, bloqueos exactos, acciones (comprometer, reprogramar, responsable, urgente).
- Responsive: en celular la Kanban se desliza por columnas y la tabla pasa a tarjetas.

## 13. Implementación de la Fase 1 (rama `feature/centro-control-operativo`)

**Archivos nuevos**

| Archivo | Propósito |
|---|---|
| `operaciones/control_service.py` | Clasificación de solo lectura: un registro por pedido comercial (raíz de enmiendas), etapa única, condiciones, tareas, semáforo, responsable actual, tiempo en etapa, bloqueos exactos, filtros, indicadores, Kanban, tabla paginada y detalle con línea de tiempo. 12 consultas por conjuntos (sin N+1). |
| `operaciones/seguimiento_service.py` | Único escritor de `Seguimiento de Pedido`: comprometer, reprogramar, responsable, prioridad. Bloqueo `FOR UPDATE`, versión esperada, idempotencia por `client_request_id`, token privado. |
| `api/control_operativo.py` | Endpoints GET (tablero, detalle, usuarios) y POST (acciones). |
| `page/centro_control_operativo/` | Página para Coordinador de Operaciones y System Manager (Kanban, tabla, filtros, detalle, acciones, responsive). |
| DocTypes `Seguimiento de Pedido`, `Seguimiento de Pedido Evento`, `Configuracion Operativa` | Compromiso con historial inmutable; configuración (zona horaria, ventana de entregados, capacidades). |
| `tests/test_centro_control_operativo.py` (21) y `..._volume.py` (4) | Pruebas funcionales, permisos, concurrencia, zona horaria y volumen. |

**Cambios a archivos existentes (mínimos)**: rol `Coordinador de Operaciones` en `fixtures/role.json` y en el filtro de fixtures de `hooks.py` (nadie lo recibe automáticamente); índice `search_index` en `Recorrido Parada.pick_list` y `Reporte de Faltante.pick_list` (solo índice; no cambia datos).

**No se toca**: Bin, SLE, GL, consecutivos, documentos históricos, estados existentes de Bodega/Facturación/Recorridos, ramas de Compras F2/F3 y Cartera B, stash, cola de trabajos.

**Reglas verificadas en pruebas**
- Sin compromiso = SIN PROGRAMAR (nunca se usa `Sales Order.delivery_date`).
- La fecha original nunca cambia; reprogramar exige motivo (≥ 10 caracteres); si estaba vencida, el incumplimiento queda marcado de forma permanente con su fecha.
- Urgente: solo Coordinador / System Manager, con motivo; queda registrado quién y cuándo autorizó.
- Un faltante bloqueado (ruta bloqueada o configuración incompleta) no cuenta como "pendiente de compras": tiene su propia lista y sigue contando como tarea abierta.
- "Hoy" se calcula en `America/Bogota` aunque el sitio local esté en `Asia/Kolkata`.

**Resultados de rendimiento (local)**: 100 pedidos de cadena real 0,77 s; 500 / 1 000 / 5 000 pedidos activos ≈ 0,7 s por tablero, 40 consultas SQL constantes, sin límite silencioso de 500.

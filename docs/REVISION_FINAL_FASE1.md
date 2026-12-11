# Revisión final de la Fase 1 — Centro de Control Operativo

Fecha: 11/12/2026 · Rama `feature/centro-control-operativo` · Base publicada `30d9e89`.

## 1. Seguridad e integridad

| Punto revisado | Resultado | Evidencia |
|---|---|---|
| Permisos del Coordinador de Operaciones | Ve el Centro, compromete, reprograma, asigna y autoriza urgentes **solo de su empresa**. En `Seguimiento de Pedido` lee, crea y escribe solo a través del servicio. En `Configuracion Operativa` edita la configuración, con validación de valores. Nadie recibe el rol automáticamente. | pruebas 10, 11, 12, 13, 25, 26 |
| Acceso directo por API, Desk y REST | `frappe.client.insert/set_value/delete` sobre `Seguimiento de Pedido` y sobre una fila de su historial: **rechazados** para Coordinador y Administrator (token privado del servicio). La Vendedora no puede listar ni leer seguimientos. | prueba 25 |
| Aislamiento por empresa | Un Coordinador de otra empresa no ve el tablero, el detalle ni la lista de seguimientos de esta empresa y no puede comprometer sus pedidos. | pruebas 13, 25 |
| Inmutabilidad del historial | Los eventos solo se agregan. La fecha original no cambia y el incumplimiento es permanente aunque luego se reprograme a tiempo. Editar una fila del historial o borrar un seguimiento se rechaza. | pruebas 08, 12, 25 |
| Pedidos con varias listas de alistamiento | Se cuentan una sola vez; la etapa la define la lista menos avanzada. | prueba 04 |
| Pedidos parcialmente entregados | Se detectan con la cadena real (una lista entregada, otra pendiente). | prueba 04 |
| Facturados con cantidades pendientes de fabricación | **Defecto encontrado y corregido.** Si un pedido entregado conservaba un faltante abierto de Producción, aparecía como "Entregado". Ahora queda en "Pendiente de abastecimiento" y marcado como parcialmente entregado. Además es visible aunque la entrega salga de la ventana de entregados. | prueba 23 |
| Pedidos históricos sin fecha | Aparecen como SIN PROGRAMAR. No se usa `delivery_date` ni se crea ningún seguimiento. | prueba 06 |
| Pedidos cancelados y enmendados | Una enmienda es el mismo pedido comercial. Un cancelado sin enmienda no aparece y no admite compromiso. | pruebas 05, 24 |
| Exactitud de indicadores | Cantidades exactas verificadas en un escenario controlado (4 activos, 1 atrasado, 1 mañana, 2 sin programar, 1 bloqueado, 1 urgente). | prueba 22 |
| Indicador = listado que abre | **Defecto encontrado y corregido.** Con un filtro de etapa o prioridad activo, los indicadores ignoraban ese filtro y el listado no. Ahora cada indicador se calcula con todos los filtros salvo el suyo. Verificado para las 14 condiciones y las 7 etapas, con tres combinaciones de filtros. | prueba 22 |

Otro defecto corregido antes de esta revisión (en la demo): un faltante con ruta bloqueada contaba como "pendiente de compras".

## 2. Rendimiento real

El servicio **no usa caché**: cada consulta lee la base de datos. Los volúmenes **no** tenían filtros ni límites involuntarios. Los tiempos se parecían entre 500 y 5.000 porque el universo procesado era siempre de unos 6.778 pedidos: la ventana de 7 días incluye 6.600 pedidos entregados localmente. Reactivar pedidos solo los cambiaba de "entregado" a "activo".

Medición corregida (la prueba ahora reporta y verifica el universo real):

| Escenario | Universo procesado | Tablero completo | Solo pedidos activos |
|---|---|---|---|
| 500 | 6.778 (654 activos) | 0,76 s · 40 consultas | 654 en 0,10 s |
| 1.000 | 6.778 (1.154 activos) | 0,75 s · 40 consultas | 1.154 en 0,16 s |
| 5.000 | 6.778 (5.154 activos) | 0,74 s · 40 consultas | 5.154 en 0,61 s |

Con solo pedidos activos el crecimiento es lineal.

**Riesgo de escala (no crítico hoy):** dos consultas recorren todas las listas de alistamiento de la empresa, y `Pick List Item.sales_order` no tiene índice (tabla del núcleo de ERPNext, no modificada). Con 6.700 filas cuestan unos 0,04 s. Si el histórico de producción supera ~100.000 filas, conviene autorizar ese índice. Es un cambio de esquema sin datos.

## 3. Regresión: las cuatro suites con fallas

Las 16 suites relacionadas se ejecutaron. Fallan cuatro; las cuatro se ejecutaron también sobre la base publicada `30d9e89` en un worktree temporal:

| Suite | Base `30d9e89` | Fase 1 | Causa verificada |
|---|---|---|---|
| `test_regression` | 4 fallas | las mismas 4 | **Código existente que viola contratos estáticos, no datos.** (a) `test_workspace_roles`: el rol "Comprador" aparece en un workspace no previsto (commit `150f03f`, Compras, 10/12). (b) `test_bodega_api_never_sets_ignore_permissions_true` y (c) `test_no_interactive_api_can_enable_fulfillment_bypass`: `api/bodega.py` asigna `pl.flags.ignore_permissions = True` en `_complete_pick_list` cuando `system_action` (commit `40816c8`, 07/10). (d) `test_jefe_bodega_api_never_calls_get_all`: `api/jefe_bodega.py` usa `frappe.get_all` (commits `2c38b50` y `a800572`, agosto y septiembre). |
| `test_produccion_ui_contract` | 4 fallas | las mismas 4 | **Contratos de interfaz desactualizados frente al código de Producción** del commit `f658b20` (11/12): tabla `<table`, `minmax(0` en CSS, endpoint `get_warehouse_requests` y clases `fg-prod-req-fab`/`fg-prod-sobre`. No son datos. |
| `test_boot_home_page` | 1 falla, 6 errores | las mismas | Tres causas distintas. (a) 4 errores: los usuarios `fg-boothp-0..3@example.com` ya existen desde el 14/10/2026 (residuo de una corrida anterior, verificado por fecha de creación). (b) 2 errores: `RecursionError` dentro de Frappe al verificar permisos del DocType `System Health Report` en la barra lateral de un System Manager; la traza no pasa por código de la app. (c) 1 falla: el fixture de la página de inicio tiene más tarjetas que las 7 esperadas por la prueba; las tarjetas de Recorridos, Cartera y Producción se agregaron en septiembre (`03cc19b`, `fdaf085`) sin actualizar la prueba. |
| `test_cartera_foundation` | 1 falla | 1 falla en la primera corrida, **pasa** en la segunda | **Dependencia de datos, verificada.** `sync_missing_obligations(limit=500)` procesa las paradas entregadas sin obligación por fecha de entrega más antigua. Delante de la parada de la prueba hay ~1.000 paradas de clientes de prueba "FG262" sin obligación, así que la de la prueba queda fuera de las 500. Al guardar obligaciones para esas paradas, la segunda corrida pasa. La suite **guarda** obligaciones y pagos: después de cada corrida se eliminaron solo las creadas por ella (sin Payment Entry, GL ni Journal Entry; conteos restaurados a 5.524 / 2.203). |

El resto de suites pasan: Ventas permisos, fixtures, perfil de módulos, Recorridos (118 y 51), Bodega faltantes y permisos, Facturación permisos, Entrega masiva, servicio de faltantes, Compras faltantes F1 y Cartera UI. **No hay defectos nuevos atribuibles a la Fase 1.**

**Riesgo existente que conviene revisar (no introducido por la Fase 1):** `ignore_permissions = True` en `_complete_pick_list` para acciones del sistema (commit `40816c8`). No lo modifico porque afecta un proceso existente de Bodega.

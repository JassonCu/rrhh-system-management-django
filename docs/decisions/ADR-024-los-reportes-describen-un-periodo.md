# ADR-024 — Los reportes describen un período, no el día en que se ejecutan

- **Estado:** Aceptado
- **Fecha:** 2026-10-01
- **Decide:** Equipo técnico
- **Fase:** Reportes

---

## Contexto

El módulo de reportes nació leyendo el presente: el contrato **vivo** de cada
persona, su asignación de **hoy**, su estado laboral materializado. Con el rango
por omisión —los últimos 30 días— eso coincide con el período y nadie lo nota.

Con un rango del pasado deja de coincidir, y el reporte cambia de contenido sin
que cambien los hechos:

- Quien trabajó en marzo y renunció en junio aparecía en el reporte de marzo
  **sin contrato, sin puesto y sin fechas**: su contrato ya no está vivo.
- Quien se trasladó de área en agosto arrastraba sus horas de marzo al área
  nueva: el filtro por departamento leía la asignación de hoy.
- Quien entró en septiembre figuraba en la plantilla de marzo, con ceros.
- El reporte de expedientes **ignoraba el rango** para elegir filas: pedir una
  semana y pedir un año devolvían exactamente lo mismo.

Un reporte que cambia cuando alguien firma un contrato no sirve para lo único
para lo que sirve un reporte: cuadrar con lo que pasó. Y un campo de fechas que
no filtra es peor que no tenerlo, porque quien lo usa cree que filtró.

Dos restricciones condicionan la solución. Primera: el estado laboral de la ficha
está **materializado y no tiene historia** (ADR-012), así que «¿qué estado tenía
en marzo?» no se puede responder con exactitud. Segunda: el alcance —quién puede
ver a quién— se resuelve con selectores (ADR-005) y es una decisión de
autorización, no una descripción del pasado.

## Alternativas consideradas

### A. Dejarlo como está y acotar el rango al presente

Prohibir rangos del pasado, o avisar en pantalla de que las columnas de estado
son de hoy.

- **Ventaja:** cero código.
- **Inconveniente:** mata el caso de uso. Un reporte de RRHH se pide, sobre todo,
  del mes que se acaba de cerrar y del año anterior. Y un aviso no impide que
  alguien exporte el archivo, lo reenvíe y lo lea sin el aviso.
- **Revertir:** trivial, pero no hay nada que revertir.

### B. Historiar todo lo que falta

Tabla temporal para el estado laboral, otra para la suspensión, y leer cada
columna con su propia historia.

- **Ventaja:** la respuesta exacta a cualquier fecha.
- **Inconveniente:** es rehacer ADR-012 por un reporte. Multiplica tablas y
  consultas para ganar precisión en una columna que casi nadie compara contra el
  pasado, y hay que poblar la historia que no se guardó.
- **Revertir:** caro: son migraciones de esquema.

### C. Leer el período con lo que ya está historiado, y decir en voz alta dónde no se puede

Contratos y asignaciones **sí** tienen historia (ADR-014): el contrato sabe
cuándo empezó y cuándo terminó de verdad, y la asignación sabe desde y hasta
cuándo. Con eso se responde casi todo. Donde no hay historia, el reporte afirma
menos, en lugar de afirmar algo falso.

- **Ventaja:** corrige el problema sin tocar el esquema; solo lectura.
- **Inconveniente:** dos consultas más por persona, y una columna —la situación
  del vínculo— pierde precisión en períodos pasados.
- **Revertir:** barato: es código de lectura con pruebas.

## Decisión

**C.** Un reporte describe el período que se le pide.

1. **Las columnas de estado se leen al cierre del período** —contrato, puesto,
   situación del vínculo, departamento—, no el día en que se ejecuta el reporte.
2. **Si el vínculo terminó dentro del período, se leen su último día**: es lo
   último que hubo que contar de esa persona. Una baja a mitad de marzo no la
   borra del reporte de marzo ni la deja con los datos de abril.
3. **El contrato del período puede estar terminado o vencido hoy.** Se busca el
   que *cubría* la fecha (`contracts.selectors.contract_spans`), no el vivo. Un
   borrador no cubre nada: nadie está contratado por un borrador.
4. **Quien no tuvo vínculo en el período no aparece** en la plantilla. No estaba.
   Los borradores pendientes se ven en Contratos, que es su sitio.
5. **El rango filtra filas en todos los reportes.** En expedientes entra el
   documento cuya **vigencia** toca el período; uno sin fechas entra siempre,
   porque no hay por dónde filtrarlo y no caduca.
6. **El alcance es la excepción y se resuelve a hoy.** Quién puede ver a quién es
   autorización (ADR-005). Si el alcance se leyera al cierre de un período
   pasado, una jefatura vería a quien estuvo en su área entonces aunque hoy no le
   reporte: un reporte histórico se volvería una forma de ver datos ajenos.
7. **Donde no hay historia, el reporte afirma menos.** La situación del vínculo
   en un período pasado se reduce a «estaba vivo» o «ya había terminado, así».
   Cuando el cierre del período es hoy —el caso normal— la fecha coincide y se
   muestra el estado real del contrato.

## Consecuencias

### Positivas
- Un reporte del pasado deja de cambiar cuando cambia el presente: el mismo
  período pedido dos veces da lo mismo.
- El filtro por departamento significa algo: el área de entonces.
- El rango de fechas filtra de verdad, lo que además acota el volumen.
- El reporte de plantilla cuadra con una nómina del mismo período, que es la
  comparación que alguien va a hacer en la Fase 8.

### Negativas (las que se aceptan a sabiendas)
- **Dos consultas más por persona** (el contrato del período y su asignación).
  El módulo ya tenía un problema de N+1 declarado; esto lo empeora y se trata
  aparte, con el resto del rendimiento.
- **La situación del vínculo pierde precisión en el pasado**: no se distingue
  «activo» de «suspendido» en marzo, porque esa historia no existe.
- **Un traslado a mitad de período cuenta en el área del cierre**, no en las dos.
  Es la regla más simple que no duplica a nadie en los totales por área.
- **Quien solo tiene un borrador desaparece** de la plantilla. Antes aparecía con
  guiones, lo que servía de lista accidental de pendientes.

### Qué habría que hacer para revertirla
Volver a `live_contract_of` en los constructores y quitar el filtro de vigencia
del expediente. Las pruebas de `apps/reports/tests/test_period_correctness.py`
fallarían en bloque, que es exactamente lo que se busca.

## Cómo se verifica

`apps/reports/tests/test_period_correctness.py`, que fija cada punto de la
decisión con un hecho: una baja posterior al período, una baja dentro del
período, un ingreso posterior, un borrador, un traslado de área, el alcance de
una jefatura y el filtro de vigencia del expediente. Cuatro de esas pruebas
fallan si se restaura el comportamiento anterior; el resto cubre las ramas que
solo existen con esta decisión.

---

## Nota de la revisión de código (1 de octubre de 2026)

La decisión no cambia; lo que sigue **corrige el registro**. Una revisión de la
implementación encontró cinco cosas que esta página afirmaba y el código no hacía,
más dos afirmaciones de más. Todas están corregidas en el código y fijadas con
pruebas en `apps/reports/tests/test_period_correctness.py` y
`apps/attendance/tests/test_period_totals.py`.

### Precisiones a la decisión

- **Un período puede contener más de un vínculo.** El punto 2 decía que una baja a
  mitad de marzo no se borra del reporte de marzo, y se borraba en cuanto hubiera
  una **recontratación** en el mismo rango: se elegía un solo vínculo —el del
  cierre— y el pie decía «0 por terminar». La plantilla lleva ahora **una fila por
  vínculo**, y el conteo de personas cuenta personas, no filas.
- **Lo esperado se acota también por el fin del vínculo de cada día**, no solo por
  «qué vínculo había». `terminate_contract` cierra el salario y el puesto, pero no
  la asignación de jornada, y `expire_contracts` solo corre cuando alguien lo
  invoca: quien se apoye en la jornada y no en el vínculo sigue esperando trabajo
  de alguien que ya no está. Medido en un caso real: 168 horas esperadas en lugar
  de 80.
- **«Ya había terminado, así» se deduce de los hechos, no del estado del
  contrato.** Entre el día en que se acaba un plazo y el día en que pasa
  `expire_contracts`, el contrato sigue diciendo «activo»: el punto 7 producía una
  fila que afirmaba a la vez «activo» y «el vínculo terminó el día 5», y daba dos
  respuestas al mismo período según si el mantenimiento ya había corrido.
- **El punto 1 también vale para el estado de un documento.** La columna de
  situación del expediente comparaba el vencimiento contra **hoy**, así que un
  documento vigente en marzo de 2025 salía «vencido» en el reporte de marzo solo
  porque caducó en junio.
- **El punto 4 vale igual para el reporte de asistencia**, donde quien no tuvo
  vínculo en el período aparecía con una fila de ceros. Esa fila además hacía que
  **poner el filtro de área cambiara el criterio** de quién entra al reporte, por
  la puerta de atrás: sin asignación no hay departamento con el que comparar.
  Expedientes y ausencias **sí** siguen sin exigir vínculo, y es deliberado: un
  expediente existe antes de que empiece el vínculo —alguien en proceso de alta ya
  tiene documentos— y una solicitud de ausencia es por sí misma la prueba de que
  hubo vínculo.

### Dos afirmaciones de más

- «**Un reporte del pasado deja de cambiar cuando cambia el presente**» es
  demasiado fuerte. Vale para las fechas, no para lo que no está historiado:
  **archivar un documento hoy lo quita del reporte de un período cerrado**, porque
  `is_active` es un booleano sin fecha, y uno subido hoy con vigencia antigua
  aparece en él. Se acepta —historiar el archivado es otra decisión, y la de
  ADR-023 es que archivar corta el acceso de verdad— pero pertenece a las
  negativas, no a las positivas.
- El saldo del reporte de ausencias **se lee a hoy**, no al cierre del período. No
  es un descuido: está declarado en el nombre de la columna («Saldo actual»), y el
  libro de ADR-015 permitiría calcularlo a una fecha si alguna vez se pide.

### Negativa aceptada que faltaba

- **Lo que no está historiado se sigue leyendo a hoy**: el archivado de un
  documento y el saldo de ausencias. Cada uno tiene su razón y su declaración,
  pero el reporte no puede prometer que el pasado es inmutable mientras existan.

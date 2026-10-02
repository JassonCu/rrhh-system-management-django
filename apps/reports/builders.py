"""Constructores de reportes: de filtros a filas.

**Regla de la app:** aquí no se consulta el ORM de otras apps directamente. Cada
reporte se arma con los **selectores** de su app de origen, que ya aplican el
alcance de quien consulta (ADR-005). Un reporte que use `Model.objects` se
saltaría esa regla y enseñaría lo que la pantalla esconde.

Por eso un reporte de asistencia pedido por una jefatura trae a su equipo, y el
mismo reporte pedido por RRHH trae a toda la organización, sin una sola línea
de código que lo distinga.

**Regla del período (ADR-024):** un reporte describe el período que se le pide,
no el día en que se ejecuta. Las columnas de estado —contrato, puesto, situación
del vínculo, departamento— se leen al **cierre** del período, o el último día del
vínculo si terminó dentro de él. El **alcance** es la excepción y se resuelve a
hoy: quién puede ver a quién es una decisión de autorización (ADR-005), no una
descripción del pasado.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from django.utils import timezone
from django.utils.translation import gettext as _

from apps.attendance import selectors as attendance_selectors
from apps.attendance.constants import IncidentType
from apps.contracts import selectors as contract_selectors
from apps.documents import selectors as document_selectors
from apps.employees.selectors import employees_visible_for
from apps.leave import selectors as leave_selectors
from apps.reports.constants import EXPORT_ROW_LIMIT


@dataclass(frozen=True)
class Column:
    """Una columna del reporte. `key` es la clave de la fila; `label` se traduce."""

    key: str
    label: str
    numeric: bool = False


@dataclass
class ReportResult:
    """El reporte ya calculado: columnas, filas y totales.

    **Los totales cubren el período completo**, aunque las filas se recorten:
    recalcularlos sobre lo recortado daría un total que no es el del período y
    nadie lo notaría. Cada salida avisa cuando recortó.
    """

    columns: list[Column]
    rows: list[dict[str, Any]]
    totals: dict[str, Any]
    truncated: bool = False

    @property
    def row_count(self) -> int:
        return len(self.rows)


@dataclass(frozen=True)
class Filters:
    """Filtros ya validados por el formulario."""

    date_from: dt.date
    date_to: dt.date
    department: Any = None

    def describe(self) -> str:
        text = f"{self.date_from} — {self.date_to}"
        return f"{text} · {self.department}" if self.department else text


@dataclass(frozen=True)
class PersonInPeriod:
    """Una persona del reporte, con el vínculo que describe el período pedido.

    `on` es la fecha a la que se leen sus datos de estado: el cierre del período,
    o el último día del vínculo si terminó dentro de él. Se calcula **una vez** y
    viaja con la persona, para que dos columnas de la misma fila no se contesten
    a fechas distintas.

    `span` es el vínculo como intervalo, no el contrato completo: lo que el
    reporte necesita de él son fechas y empresa. Cuando hace falta el contrato
    —para imprimir su tipo— se trae con `contract`, y se trae de la lista que ya
    está en memoria.
    """

    employee: Any
    span: Any
    on: dt.date
    assignment: Any = None

    @property
    def was_employed(self) -> bool:
        """Si hubo vínculo en el período. Sin él, no hay nada que contar."""
        return self.span is not None

    @property
    def department_id(self) -> int | None:
        return self.assignment.position.department_id if self.assignment else None

    @property
    def position_title(self) -> str:
        return self.assignment.position.title if self.assignment else "—"


def _people(user, filters: Filters) -> list[PersonInPeriod]:
    """Personas al alcance, con su vínculo del período, acotadas por departamento.

    El departamento filtra **dentro** del alcance: nunca lo amplía. Y se lee al
    cierre del período, no hoy: con el de hoy, un reporte de marzo cambia de
    contenido cuando alguien cambia de área en agosto.

    Todo se resuelve en bloque —vínculos y asignaciones en dos consultas, no dos
    por persona—: un reporte cuyo costo crece con la gente es un reporte que deja
    de servir justo cuando hay gente.
    """
    employees = list(employees_visible_for(user).select_related("person"))
    spans = contract_selectors.contract_spans(
        [employee.pk for employee in employees], start=filters.date_from, end=filters.date_to
    )
    assignments = contract_selectors.primary_assignments_in(
        [span.contract_id for group in spans.values() for span in group],
        start=filters.date_from,
        end=filters.date_to,
    )

    people: list[PersonInPeriod] = []
    for employee in employees:
        person = _in_period(employee, spans.get(employee.pk, ()), assignments, filters)
        if filters.department is not None and person.department_id != filters.department.pk:
            continue
        people.append(person)
    return people


def _in_period(employee, spans, assignments, filters: Filters) -> PersonInPeriod:
    """Resuelve el vínculo que describe el período y la fecha a la que preguntarle.

    Primero el contrato que cubría el **cierre**. Si no hay —el vínculo terminó
    dentro del período—, el último que lo tocó, y la foto se toma su último día:
    es lo último que hubo que contar de esa persona.
    """
    span = next((candidate for candidate in spans if candidate.covers(filters.date_to)), None)
    on = filters.date_to
    if span is None:
        # Las listas vienen de la más reciente a la más antigua.
        span = next(iter(spans), None)
        if span is not None:
            on = span.end or filters.date_to
    return PersonInPeriod(
        employee=employee,
        span=span,
        on=on,
        assignment=_assignment_at(assignments, span, on),
    )


def _assignment_at(assignments, span, on: dt.date):
    if span is None:
        return None
    return next(
        (
            assignment
            for assignment in assignments.get(span.contract_id, ())
            if assignment.covers(on)
        ),
        None,
    )


def _status_at(person: PersonInPeriod, contract) -> str:
    """Situación del vínculo a la fecha del reporte, no la de hoy.

    El estado laboral de la ficha está materializado y **no tiene historia**
    (ADR-012): dice lo que pasa hoy. De un período solo puede afirmarse algo más
    modesto: si el vínculo seguía vivo esa fecha, o si ya había terminado y cómo.
    Cuando el cierre del período es hoy —el caso normal— la fecha coincide y el
    estado del contrato es el bueno.
    """
    end = person.span.end
    if end is not None and end <= person.on:
        return contract.get_status_display()
    if person.on >= timezone.localdate():
        return contract.get_status_display()
    # Vivo esa fecha. No puede decirse más: la suspensión tampoco tiene historia.
    return _("Active")


def _minutes_to_hours(minutes: int) -> Decimal:
    return (Decimal(minutes) / Decimal(60)).quantize(Decimal("0.01"))


# --------------------------------------------------------------------------- #
# Asistencia
# --------------------------------------------------------------------------- #


def attendance_report(user, filters: Filters) -> ReportResult:
    columns = [
        Column("employee_code", _("Code")),
        Column("employee", _("Employee")),
        Column("expected_hours", _("Expected hours"), numeric=True),
        Column("worked_hours", _("Worked hours"), numeric=True),
        Column("balance_hours", _("Difference"), numeric=True),
        Column("late", _("Late arrivals"), numeric=True),
        Column("absences", _("Absences"), numeric=True),
    ]
    people = _people(user, filters)
    totals_by_employee = attendance_selectors.period_totals(
        [person.employee.pk for person in people], filters.date_from, filters.date_to
    )

    rows: list[dict[str, Any]] = []
    # Los totales se acumulan en **minutos** y se convierten una sola vez al
    # final: sumar horas ya redondeadas hace que el pie de la tabla no cuadre
    # con sus propias filas.
    expected_total = worked_total = 0
    for person in people:
        employee = person.employee
        summary = totals_by_employee[employee.pk]
        expected, worked = summary.expected_minutes, summary.worked_minutes
        expected_total += expected
        worked_total += worked
        rows.append(
            {
                "employee_code": employee.employee_code,
                "employee": employee.person.full_name,
                "expected_hours": _minutes_to_hours(expected),
                "worked_hours": _minutes_to_hours(worked),
                "balance_hours": _minutes_to_hours(worked - expected),
                "late": summary.count(IncidentType.LATE),
                "absences": summary.count(IncidentType.ABSENCE),
            }
        )

    totals = {
        "expected_hours": _minutes_to_hours(expected_total),
        "worked_hours": _minutes_to_hours(worked_total),
        "balance_hours": _minutes_to_hours(worked_total - expected_total),
        "late": sum(row["late"] for row in rows),
        "absences": sum(row["absences"] for row in rows),
    }
    return _limited(ReportResult(columns=columns, rows=rows, totals=totals))


# --------------------------------------------------------------------------- #
# Ausencias
# --------------------------------------------------------------------------- #


def leave_report(user, filters: Filters) -> ReportResult:
    columns = [
        Column("employee_code", _("Code")),
        Column("employee", _("Employee")),
        Column("leave_type", _("Type")),
        Column("start_date", _("From")),
        Column("end_date", _("To")),
        Column("working_days", _("Working days"), numeric=True),
        Column("status", _("Status")),
        Column("balance", _("Balance today"), numeric=True),
    ]
    # Aquí no se exige vínculo en el período: lo que se lista son las solicitudes
    # que caen en él, y una solicitud es por sí misma la prueba de que lo hubo.
    people = {person.employee.pk: person.employee for person in _people(user, filters)}
    requests = (
        leave_selectors.requests_visible_for(user)
        .filter(
            employee__in=people.keys(),
            start_date__lte=filters.date_to,
            end_date__gte=filters.date_from,
        )
        .order_by("employee__person__last_name", "start_date")
    )

    balances = leave_selectors.balances_of(people.keys())
    rows: list[dict[str, Any]] = []
    for item in requests:
        rows.append(
            {
                "employee_code": item.employee.employee_code,
                "employee": item.employee.person.full_name,
                "leave_type": item.leave_type.name,
                "start_date": item.start_date,
                "end_date": item.end_date,
                "working_days": item.working_days,
                "status": item.get_status_display(),
                "balance": balances.get((item.employee_id, item.leave_type_id), Decimal("0")),
            }
        )

    totals = {"working_days": sum((row["working_days"] for row in rows), Decimal("0"))}
    return _limited(ReportResult(columns=columns, rows=rows, totals=totals))


# --------------------------------------------------------------------------- #
# Plantilla y contratos
# --------------------------------------------------------------------------- #


def headcount_report(user, filters: Filters) -> ReportResult:
    """Plantilla **del período** con su contrato de entonces.

    Quien no tuvo vínculo en el período no aparece: no estaba en la plantilla. Un
    contrato en borrador tampoco cuenta —nadie está contratado por un borrador—;
    los borradores pendientes se ven en Contratos, que es su sitio.

    **Sin importes**: el salario tiene su propio permiso y un reporte no es la
    puerta de atrás para verlo (§J.2).
    """
    columns = [
        Column("employee_code", _("Code")),
        Column("employee", _("Employee")),
        Column("hire_date", _("Hire date")),
        Column("status", _("Status")),
        Column("contract_type", _("Contract")),
        Column("contract_start", _("Contract start")),
        Column("contract_end", _("Contract end")),
        Column("position", _("Position")),
    ]
    people = [person for person in _people(user, filters) if person.was_employed]
    # El tipo de contrato es lo único que hay que leer del contrato en sí: se
    # traen todos de una vez, no uno por fila.
    contracts = contract_selectors.contracts_by_id([person.span.contract_id for person in people])

    rows: list[dict[str, Any]] = []
    for person in people:
        contract = contracts[person.span.contract_id]
        rows.append(
            {
                "employee_code": person.employee.employee_code,
                "employee": person.employee.person.full_name,
                "hire_date": person.employee.hire_date,
                "status": _status_at(person, contract),
                "contract_type": contract.get_contract_type_display(),
                "contract_start": person.span.start,
                # El fin que importa es el **efectivo**: una baja anticipada
                # termina el vínculo aunque el plazo pactado dijera otra cosa.
                "contract_end": person.span.end,
                "position": person.position_title,
            }
        )

    ending = [
        row
        for row in rows
        if row["contract_end"] and filters.date_from <= row["contract_end"] <= filters.date_to
    ]
    totals = {
        "employee_code": _("%(count)s people") % {"count": len(rows)},
        "contract_end": _("%(count)s ending") % {"count": len(ending)},
    }
    return _limited(ReportResult(columns=columns, rows=rows, totals=totals))


# --------------------------------------------------------------------------- #
# Expedientes
# --------------------------------------------------------------------------- #


def documents_report(user, filters: Filters) -> ReportResult:
    """Qué hay en cada expediente y qué vence **en el período pedido**.

    El rango filtra por vigencia, no por fecha de carga: entra el documento cuya
    vigencia toca el período. Un documento sin fechas no tiene por dónde
    filtrarse y entra siempre: un diploma no caduca.

    **No** revela el contenido de un documento confidencial: solo que existe,
    igual que la ficha (ADR-023).
    """
    columns = [
        Column("employee_code", _("Code")),
        Column("employee", _("Employee")),
        Column("document_type", _("Type")),
        Column("title", _("Title")),
        Column("issued_on", _("Issued")),
        Column("expires_on", _("Expires")),
        Column("state", _("Status")),
    ]
    people = {person.employee.pk for person in _people(user, filters)}
    documents = (
        document_selectors.documents_in_period(
            user, date_from=filters.date_from, date_to=filters.date_to
        )
        .filter(employee__in=people)
        .order_by("employee__person__last_name", "expires_on")
    )

    rows: list[dict[str, Any]] = []
    expiring = 0
    for document in documents:
        in_window = (
            document.expires_on is not None
            and filters.date_from <= document.expires_on <= filters.date_to
        )
        expiring += 1 if in_window else 0
        rows.append(
            {
                "employee_code": document.employee.employee_code,
                "employee": document.employee.person.full_name,
                "document_type": document.document_type.name,
                "title": (
                    document.title
                    if document_selectors.can_open(user, document)
                    else _("Confidential document")
                ),
                "issued_on": document.issued_on,
                "expires_on": document.expires_on,
                "state": _("expired")
                if document.is_expired
                else (_("expiring soon") if in_window else _("current")),
            }
        )

    totals = {
        "employee_code": _("%(count)s documents") % {"count": len(rows)},
        "expires_on": _("%(count)s in the period") % {"count": expiring},
    }
    return _limited(ReportResult(columns=columns, rows=rows, totals=totals))


# --------------------------------------------------------------------------- #
# Registro
# --------------------------------------------------------------------------- #

BUILDERS = {
    "attendance": attendance_report,
    "leave": leave_report,
    "headcount": headcount_report,
    "documents": documents_report,
}


def _limited(result: ReportResult) -> ReportResult:
    """Corta el reporte en el tope y **lo dice**: un total a medias engaña."""
    if len(result.rows) > EXPORT_ROW_LIMIT:
        result.rows = result.rows[:EXPORT_ROW_LIMIT]
        result.truncated = True
    return result

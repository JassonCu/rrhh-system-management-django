"""Consultas de lectura de asistencia (ADR-005).

El alcance no se reinventa: se apoya en `employees.employees_visible_for`, que ya
resuelve «lo propio, lo de mi equipo o toda la organización». Si mañana cambia la
regla de alcance, cambia en un solo sitio.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from django.db.models import Count, Q, QuerySet
from django.shortcuts import get_object_or_404
from django.utils import timezone

from apps.attendance.constants import IncidentStatus
from apps.attendance.models import (
    AttendanceEntry,
    AttendanceIncident,
    ScheduleAssignment,
    WorkSchedule,
    WorkScheduleDay,
)
from apps.contracts.selectors import contract_spans, live_contract_of
from apps.core.models import Holiday
from apps.employees.selectors import employees_visible_for


def _day(on: dt.date | None) -> dt.date:
    return on or timezone.localdate()


def entries_visible_for(user) -> QuerySet[AttendanceEntry]:
    """Marcajes que este usuario puede ver: los de las fichas a su alcance."""
    if not user.is_authenticated:
        return AttendanceEntry.objects.none()
    return AttendanceEntry.objects.filter(employee__in=employees_visible_for(user)).select_related(
        "employee__person"
    )


def incidents_visible_for(user) -> QuerySet[AttendanceIncident]:
    if not user.is_authenticated:
        return AttendanceIncident.objects.none()
    return AttendanceIncident.objects.filter(
        employee__in=employees_visible_for(user)
    ).select_related("employee__person")


def get_entry_or_404(user, *, pk: int) -> AttendanceEntry:
    """Marcaje dentro del alcance; fuera de él, 404 y no 403."""
    return get_object_or_404(entries_visible_for(user), pk=pk)


def get_incident_or_404(user, *, pk: int) -> AttendanceIncident:
    return get_object_or_404(incidents_visible_for(user), pk=pk)


def open_entry_for(employee) -> AttendanceEntry | None:
    """Segmento sin salida. La base garantiza que no haya más de uno."""
    return employee.attendance_entries.filter(check_out_at__isnull=True).first()


def entries_for_day(employee, day: dt.date | None = None) -> QuerySet[AttendanceEntry]:
    return employee.attendance_entries.filter(work_date=_day(day)).order_by("check_in_at")


def worked_minutes(employee, day: dt.date | None = None) -> int:
    """Minutos trabajados en el día, sumando segmentos cerrados.

    No se almacena: guardarlo sería un total que puede divergir del detalle.
    """
    return sum(entry.minutes for entry in entries_for_day(employee, day))


def schedule_assignment_for(contract, on: dt.date | None = None) -> ScheduleAssignment | None:
    """Jornada vigente de un contrato en una fecha."""
    day = _day(on)
    return (
        contract.schedule_assignments.filter(
            Q(end_date__isnull=True) | Q(end_date__gte=day), start_date__lte=day
        )
        .select_related("work_schedule")
        .first()
    )


def schedule_day_for(employee, day: dt.date | None = None) -> WorkScheduleDay | None:
    """Qué debía trabajar esa persona ese día, según su jornada vigente.

    Devuelve `None` si no hay contrato vivo, si no tiene jornada asignada o si
    ese día es de descanso.
    """
    day = _day(day)
    contract = live_contract_of(employee.pk)
    if contract is None:
        return None
    assignment = schedule_assignment_for(contract, day)
    if assignment is None:
        return None
    return assignment.work_schedule.days.filter(weekday=day.weekday()).first()


def is_holiday(company_id: int, day: dt.date) -> bool:
    """Si ese día es feriado para la empresa."""
    return Holiday.objects.filter(company_id=company_id, date=day).exists()


def expected_minutes(employee, day: dt.date | None = None) -> int:
    """Minutos que la jornada espera ese día.

    Cero si es día de descanso, si no hay jornada asignada o si es **feriado**:
    en un feriado no se espera trabajo, así que faltar no es una ausencia y
    trabajar es tiempo extra.
    """
    day = _day(day)
    contract = live_contract_of(employee.pk)
    if contract is None or is_holiday(contract.company_id, day):
        return 0
    scheduled = schedule_day_for(employee, day)
    return scheduled.expected_minutes if scheduled is not None else 0


def open_incidents_for(user) -> QuerySet[AttendanceIncident]:
    return incidents_visible_for(user).filter(status=IncidentStatus.OPEN).order_by("-work_date")


def day_summary(employee, day: dt.date | None = None) -> dict:
    """Resumen de un día: lo esperado, lo trabajado y sus incidencias."""
    day = _day(day)
    return {
        "date": day,
        "expected_minutes": expected_minutes(employee, day),
        "worked_minutes": worked_minutes(employee, day),
        "entries": list(entries_for_day(employee, day)),
        "incidents": list(employee.attendance_incidents.filter(work_date=day)),
        "open_entry": open_entry_for(employee),
    }


def period_summary(employee, start: dt.date, end: dt.date) -> list[dict]:
    """Resumen día a día de un período. Es la base del reporte de la Fase 5."""
    days = (end - start).days
    return [day_summary(employee, start + dt.timedelta(days=offset)) for offset in range(days + 1)]


# --------------------------------------------------------------------------- #
# Totales de un período, en bloque
# --------------------------------------------------------------------------- #


@dataclass
class PeriodTotals:
    """Lo esperado, lo trabajado y las incidencias de una persona en un rango.

    En **minutos**: redondear a horas es decisión de quien presenta, no de quien
    calcula, y sumar horas ya redondeadas no cuadra con sus propias filas.
    """

    expected_minutes: int = 0
    worked_minutes: int = 0
    #: Incidencias **sin resolver**, por tipo. Una justificada no se cuenta: la
    #: falta que abre una incapacidad aprobada después del cierre dejaría el
    #: mismo reporte distinto según el orden en que pasaron las cosas.
    incidents: dict[str, int] = field(default_factory=dict)

    def count(self, incident_type: str) -> int:
        return self.incidents.get(incident_type, 0)


def period_totals(employee_ids, start: dt.date, end: dt.date) -> dict[int, PeriodTotals]:
    """Totales de asistencia de **varias** personas en un rango, en pocas consultas.

    `period_summary` responde día a día y para una persona: es lo que necesita la
    pantalla de un día, y es lo que un reporte de cien personas por un mes no
    puede pagar —cada día costaba media docena de consultas, y hay que multiplicar
    por persona y por día—. Aquí se trae todo de una vez y el calendario se
    recorre en memoria: el costo deja de crecer con la gente.

    Lo esperado se calcula con el contrato y la jornada **de cada día**, no con
    los de hoy: un reporte describe su período (ADR-024). Por eso alguien que ya
    no trabaja aquí sigue teniendo horas esperadas en los meses que trabajó.

    No devuelve marcajes ni el segmento abierto: un reporte de período no los usa,
    y traerlos era la mitad del costo.
    """
    totals = {employee_id: PeriodTotals() for employee_id in employee_ids}
    if not totals or end < start:
        return totals

    spans = contract_spans(totals.keys(), start=start, end=end)
    schedules = _schedule_spans([span.contract_id for group in spans.values() for span in group])
    holidays = _holidays_between(
        {span.company_id for group in spans.values() for span in group}, start, end
    )

    for employee_id, group in spans.items():
        for day in _days_between(start, end):
            span = next((candidate for candidate in group if candidate.covers(day)), None)
            if span is None or (span.company_id, day) in holidays:
                continue
            totals[employee_id].expected_minutes += _scheduled_minutes(
                schedules.get(span.contract_id, ()), day
            )

    for employee_id, minutes in _worked_between(totals.keys(), start, end).items():
        totals[employee_id].worked_minutes = minutes

    for (employee_id, incident_type), count in _incidents_between(
        totals.keys(), start, end
    ).items():
        totals[employee_id].incidents[incident_type] = count

    return totals


def _days_between(start: dt.date, end: dt.date):
    for offset in range((end - start).days + 1):
        yield start + dt.timedelta(days=offset)


def _schedule_spans(contract_ids) -> dict[int, list[tuple]]:
    """Jornadas vigentes de esos contratos, como intervalos con sus minutos.

    Se guarda `{día de la semana: minutos}` en lugar de la jornada: el bucle solo
    pregunta eso, y resolverlo una vez por jornada evita repetirlo por día.
    """
    spans: dict[int, list[tuple]] = {}
    if not contract_ids:
        return spans
    assignments = ScheduleAssignment.objects.filter(
        contract_id__in=set(contract_ids)
    ).prefetch_related("work_schedule__days")
    minutes_by_schedule: dict[int, dict[int, int]] = {}
    for assignment in assignments:
        schedule_id = assignment.work_schedule_id
        if schedule_id not in minutes_by_schedule:
            minutes_by_schedule[schedule_id] = {
                day.weekday: day.expected_minutes for day in assignment.work_schedule.days.all()
            }
        spans.setdefault(assignment.contract_id, []).append(
            (assignment.start_date, assignment.end_date, minutes_by_schedule[schedule_id])
        )
    return spans


def _scheduled_minutes(spans, day: dt.date) -> int:
    for start_date, end_date, minutes in spans:
        if start_date <= day and (end_date is None or day <= end_date):
            return minutes.get(day.weekday(), 0)
    return 0


def _holidays_between(company_ids, start: dt.date, end: dt.date) -> set[tuple[int, dt.date]]:
    if not company_ids:
        return set()
    return set(
        Holiday.objects.filter(
            company_id__in=company_ids, date__gte=start, date__lte=end
        ).values_list("company_id", "date")
    )


def _worked_between(employee_ids, start: dt.date, end: dt.date) -> dict[int, int]:
    """Minutos trabajados por persona. Se suman aquí y no en SQL a propósito.

    `AttendanceEntry.minutes` es una propiedad: la resta de dos marcas de tiempo.
    Repetirla en SQL sería una segunda definición de «cuánto trabajó», que es
    justo la clase de duplicado que se paga cuando una de las dos cambia.
    """
    worked: dict[int, int] = {}
    rows = AttendanceEntry.objects.filter(
        employee_id__in=employee_ids,
        work_date__gte=start,
        work_date__lte=end,
        check_out_at__isnull=False,
    ).values_list("employee_id", "check_in_at", "check_out_at")
    for employee_id, check_in, check_out in rows:
        minutes = int((check_out - check_in).total_seconds() // 60)
        worked[employee_id] = worked.get(employee_id, 0) + minutes
    return worked


def _incidents_between(employee_ids, start: dt.date, end: dt.date) -> dict[tuple[int, str], int]:
    rows = (
        AttendanceIncident.objects.filter(
            employee_id__in=employee_ids, work_date__gte=start, work_date__lte=end
        )
        .exclude(status=IncidentStatus.JUSTIFIED)
        .values_list("employee_id", "incident_type")
        .annotate(total=Count("id"))
    )
    return {(employee_id, incident_type): total for employee_id, incident_type, total in rows}


def schedules_visible_for(user) -> QuerySet[WorkSchedule]:
    """Catálogo de jornadas. Quien tiene el permiso las ve todas."""
    if not user.is_authenticated or not user.has_perm("attendance.view_workschedule"):
        return WorkSchedule.objects.none()
    return WorkSchedule.objects.prefetch_related("days")

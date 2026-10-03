"""`period_totals`: lo esperado se acota al vínculo **de cada día**.

Es la pieza que hace que un reporte de asistencia de cien personas por un mes
cueste once consultas en lugar de mil setecientas, así que conviene que su
aritmética esté fijada y no solo medida una vez.

La diferencia con el camino viejo —`period_summary` día a día, que todavía usa la
pantalla de un día— no es solo de costo: el viejo preguntaba por el contrato
**vivo hoy** y después le pedía su jornada sin acotar los días al contrato. Eso
cobraba horas esperadas de días en que el vínculo ya no existía. Estas pruebas
fijan el número correcto para que las dos definiciones no se separen más.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from apps.attendance import selectors, services
from apps.contracts import selectors as contract_selectors
from apps.contracts import services as contract_services
from apps.contracts.constants import TerminationReason
from apps.core.models import Company, Holiday

pytestmark = pytest.mark.django_db

#: Marzo de 2025 completo: 21 días laborales de lunes a viernes.
MARCH = (dt.date(2025, 3, 1), dt.date(2025, 3, 31))

#: La jornada de referencia espera 480 minutos (09:00 menos una hora de almuerzo).
WORKDAY = 480


def _expected(employee) -> int:
    return selectors.period_totals([employee.pk], *MARCH)[employee.pk].expected_minutes


def test_a_fixed_term_stops_expecting_work_when_its_term_runs_out(hire, schedule) -> None:
    """El plazo acaba el día 14: del 15 en adelante no se espera trabajo.

    Y no hace falta que haya corrido `expire_contracts`. El camino viejo cobraba
    el mes entero —168 h en lugar de 80— porque preguntaba por la jornada, que
    sigue asignada, en lugar de por el vínculo, que ya se había acabado.
    """
    contract = hire(
        start=dt.date(2025, 1, 1), contract_type="FIXED_TERM", end_date=dt.date(2025, 3, 14)
    )
    services.assign_schedule(
        contract=contract,
        work_schedule=schedule,
        start_date=dt.date(2025, 1, 1),
        actor=None,
        request=None,
    )
    assert contract.status == "ACTIVE", "el escenario necesita que el comando no haya corrido"

    # Del 3 al 14 de marzo de 2025 hay 10 días laborales.
    assert _expected(contract.employee) == 10 * WORKDAY


def test_a_termination_stops_expecting_work_the_day_after(working) -> None:
    """La baja del 10 no deja horas esperadas el 11, aunque la jornada siga asignada.

    `terminate_contract` cierra el salario y el puesto, pero **no** la asignación
    de jornada: quien se apoye en ella y no en el vínculo seguirá esperando
    trabajo de alguien que ya no está.
    """
    employee = working()
    contract_services.terminate_contract(
        contract=contract_selectors.live_contract_of(employee.pk),
        termination_date=dt.date(2025, 3, 10),
        reason=TerminationReason.RESIGNATION,
        actor=None,
        request=None,
    )

    # Del 3 al 10 de marzo hay 6 días laborales.
    assert _expected(employee) == 6 * WORKDAY


def test_two_relationships_in_the_same_month_each_count_with_their_own_schedule(
    working, hire, schedule, other_position
) -> None:
    """Quien sale y vuelve a entrar suma los dos tramos, cada uno con su jornada.

    El camino viejo veía un solo contrato —el vivo— y le aplicaba su jornada a
    todo el mes, así que el tramo anterior desaparecía o se contaba mal.
    """
    from apps.attendance.models import WorkScheduleDay

    employee = working()
    contract_services.terminate_contract(
        contract=contract_selectors.live_contract_of(employee.pk),
        termination_date=dt.date(2025, 3, 10),
        reason=TerminationReason.RESIGNATION,
        actor=None,
        request=None,
    )

    # Media jornada para el segundo vínculo: 300 minutos al día.
    part_time = schedule.__class__.objects.create(
        code="MED", name="Media jornada", weekly_hours=25, grace_minutes=10
    )
    for weekday in range(5):
        WorkScheduleDay.objects.create(
            work_schedule=part_time,
            weekday=weekday,
            start_time=dt.time(8, 0),
            end_time=dt.time(13, 0),
            break_minutes=0,
        )
    second = hire(employee=employee, start=dt.date(2025, 3, 20), on_position=other_position)
    services.assign_schedule(
        contract=second,
        work_schedule=part_time,
        start_date=dt.date(2025, 3, 20),
        actor=None,
        request=None,
    )

    # 6 días laborales del 3 al 10, más 8 del 20 al 31.
    assert _expected(employee) == 6 * WORKDAY + 8 * 300


def test_a_holiday_of_another_company_does_not_discount_anything(working, company) -> None:
    """El feriado es de una empresa, no del calendario del servidor."""
    employee = working()
    other = Company.objects.create(
        code="OTR", legal_name="Otra Empresa, S.A.", tax_id="7654321-8", country="GT"
    )
    Holiday.objects.create(company=other, date=dt.date(2025, 3, 3), name="Fiesta ajena")

    assert _expected(employee) == 21 * WORKDAY

    Holiday.objects.create(company=company, date=dt.date(2025, 3, 3), name="Fiesta propia")

    assert _expected(employee) == 20 * WORKDAY


def test_the_totals_match_the_day_by_day_summary_when_nothing_ended(working) -> None:
    """Con el vínculo vivo todo el mes, lo nuevo y lo viejo tienen que coincidir.

    Es la prueba de paridad: donde no hay diferencia declarada, no debe haberla.
    """
    employee = working()
    services.check_in(employee=employee, actor=None, request=None, at=_at(dt.date(2025, 3, 3), 8))
    services.check_out(employee=employee, actor=None, request=None, at=_at(dt.date(2025, 3, 3), 17))

    totals = selectors.period_totals([employee.pk], *MARCH)[employee.pk]
    days = selectors.period_summary(employee, *MARCH)

    assert totals.expected_minutes == sum(day["expected_minutes"] for day in days)
    assert totals.worked_minutes == sum(day["worked_minutes"] for day in days)
    assert Decimal(totals.worked_minutes) == Decimal(9 * 60)


def _at(day: dt.date, hour: int) -> dt.datetime:
    from apps.attendance.tests.conftest import at

    return at(day, hour)

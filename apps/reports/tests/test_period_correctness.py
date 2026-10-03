"""Un reporte describe el período que se le pide, no el día en que se ejecuta.

Es la regla de ADR-024. Sin ella un reporte del pasado cambia de contenido cada
vez que alguien firma un contrato, cambia de área o se da de baja, y entonces no
sirve para lo único que sirve un reporte: cuadrar con lo que pasó.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from apps.accounts.constants import Role
from apps.attendance import services as attendance_services
from apps.attendance.tests.conftest import at
from apps.contracts import selectors as contract_selectors
from apps.contracts import services as contract_services
from apps.contracts.constants import TerminationReason
from apps.departments.models import Department, DepartmentHeadship
from apps.documents import services as document_services
from apps.positions.models import Position
from apps.reports import services
from apps.reports.builders import Filters
from apps.reports.tests.conftest import PDF_BYTES

pytestmark = pytest.mark.django_db

#: El período de referencia: una semana de marzo de 2025, ya pasada. Que esté en
#: el pasado es el punto de todo este archivo.
MARCH = Filters(date_from=dt.date(2025, 3, 3), date_to=dt.date(2025, 3, 7))


@pytest.fixture
def hr(client, make_user):
    account = make_user("rrhh.periodo@example.com", Role.HR_ADMIN)
    client.force_login(account)
    return account


def _row_of(result, employee):
    return next(
        (row for row in result.rows if row["employee_code"] == employee.employee_code), None
    )


def _upload_file(tag: str) -> SimpleUploadedFile:
    """Un archivo distinto por documento: el expediente rechaza el mismo contenido
    dos veces en el mismo tipo, y aquí no se prueba eso."""
    return SimpleUploadedFile("doc.pdf", PDF_BYTES + tag.encode(), content_type="application/pdf")


# --- El contrato del período, no el de hoy ----------------------------------- #


def test_a_terminated_contract_still_describes_the_period_it_covered(hr, working) -> None:
    """Quien trabajó en marzo trabajó en marzo, aunque se haya ido en junio.

    Antes se preguntaba por el contrato **vivo**: una baja posterior dejaba la
    fila del reporte de marzo sin contrato, sin puesto y sin fechas.
    """
    employee = working()
    contract_services.terminate_contract(
        contract=contract_selectors.live_contract_of(employee.pk),
        termination_date=dt.date(2025, 6, 30),
        reason=TerminationReason.RESIGNATION,
        actor=None,
        request=None,
    )

    result = services.build(slug="headcount", user=hr, filters=MARCH)

    row = _row_of(result, employee)
    assert row is not None, "la persona desapareció del período que sí trabajó"
    assert row["contract_start"] == dt.date(2025, 1, 1)
    assert row["position"] == "Desarrollador II"
    assert row["contract_end"] == dt.date(2025, 6, 30)
    # En marzo el vínculo estaba vivo: el reporte no debe adelantar la baja.
    assert row["status"] == "Activo"


def test_a_relationship_that_ended_inside_the_period_is_read_at_its_last_day(hr, working) -> None:
    """Si el vínculo terminó dentro del período, la foto se toma su último día."""
    employee = working()
    contract_services.terminate_contract(
        contract=contract_selectors.live_contract_of(employee.pk),
        termination_date=dt.date(2025, 3, 5),
        reason=TerminationReason.RESIGNATION,
        actor=None,
        request=None,
    )

    result = services.build(slug="headcount", user=hr, filters=MARCH)

    row = _row_of(result, employee)
    assert row is not None
    assert row["contract_end"] == dt.date(2025, 3, 5)
    assert row["status"] == "Dado de baja"
    # El puesto es lo que demuestra **a qué fecha** se leyó la fila: la baja cierra
    # la asignación ese día, así que preguntarle al cierre del período (el 7) la
    # dejaría sin puesto. Sin esta aserción la prueba pasa igual si la fecha se
    # queda en el cierre, y entonces no prueba lo que dice su nombre.
    assert row["position"] == "Desarrollador II"


def test_someone_hired_after_the_period_is_not_in_its_headcount(hr, working) -> None:
    """No estaba en la plantilla de marzo quien entró en septiembre del año siguiente."""
    past = working()
    future = working(start=dt.date(2026, 9, 1))

    result = services.build(slug="headcount", user=hr, filters=MARCH)

    assert _row_of(result, past) is not None
    assert _row_of(result, future) is None


def test_a_draft_contract_is_nobody_in_the_headcount(hr, draft) -> None:
    """Nadie está contratado por un borrador: los borradores se ven en Contratos."""
    contract = draft(start=dt.date(2025, 1, 1))

    result = services.build(slug="headcount", user=hr, filters=MARCH)

    assert _row_of(result, contract.employee) is None


def test_the_attendance_of_someone_who_already_left_still_adds_up(hr, working) -> None:
    """Las horas de marzo no se borran porque la persona se fuera en junio.

    Lo esperado se calculaba con el contrato **vivo**: para quien ya no está, la
    jornada esperada salía cero y el reporte mostraba un saldo de horas a favor
    que nunca existió.
    """
    employee = working()
    for offset in range(5):  # lunes a viernes de la semana del reporte
        day = dt.date(2025, 3, 3) + dt.timedelta(days=offset)
        attendance_services.check_in(employee=employee, actor=None, request=None, at=at(day, 8))
        attendance_services.check_out(employee=employee, actor=None, request=None, at=at(day, 17))
    contract_services.terminate_contract(
        contract=contract_selectors.live_contract_of(employee.pk),
        termination_date=dt.date(2025, 6, 30),
        reason=TerminationReason.RESIGNATION,
        actor=None,
        request=None,
    )

    result = services.build(slug="attendance", user=hr, filters=MARCH)

    row = _row_of(result, employee)
    assert row is not None
    assert row["expected_hours"] == Decimal("40.00")  # 8 h por día laboral
    assert row["worked_hours"] == Decimal("45.00")  # marcó 9 h sin cerrar el almuerzo


# --- El departamento del período, no el de hoy ------------------------------- #


def test_the_department_filter_uses_the_area_of_the_period(hr, working, department, grade) -> None:
    """Quien cambió de área en junio seguía en la anterior en marzo.

    Con el departamento de hoy, un traslado reescribe los reportes del pasado:
    las horas de marzo se mudan de área solas.
    """
    employee = working()
    sales = Department.objects.create(company=department.company, code="VEN", name="Ventas")
    seller = Position.objects.create(
        department=sales, job_grade=grade, code="VEN-1", title="Ejecutivo de ventas"
    )
    contract_services.add_assignment(
        contract=contract_selectors.live_contract_of(employee.pk),
        position=seller,
        start_date=dt.date(2025, 6, 1),
        actor=None,
        request=None,
    )

    in_tech = services.build(
        slug="headcount",
        user=hr,
        filters=Filters(date_from=MARCH.date_from, date_to=MARCH.date_to, department=department),
    )
    in_sales = services.build(
        slug="headcount",
        user=hr,
        filters=Filters(date_from=MARCH.date_from, date_to=MARCH.date_to, department=sales),
    )

    row = _row_of(in_tech, employee)
    assert row is not None, "en marzo estaba en Tecnología"
    assert _row_of(in_sales, employee) is None, "en marzo todavía no estaba en Ventas"
    # Y el puesto que se imprime es el de entonces, no el de ahora.
    assert row["position"] == "Desarrollador II"


def test_the_scope_is_still_resolved_today(
    client, make_user, make_employee, working, department
) -> None:
    """El alcance **no** se mueve con el período: es autorización, no descripción.

    Leerlo al cierre de un período pasado le daría a una jefatura la gente que
    estuvo en su área entonces, aunque hoy no le reporte: un reporte histórico se
    volvería una forma de ver datos ajenos (ADR-005).
    """
    employee = working()  # su puesto es de Tecnología
    head = make_user("jefatura.periodo@example.com", Role.MANAGER)
    other = Department.objects.create(company=department.company, code="ADM", name="Administración")
    DepartmentHeadship.objects.create(
        department=other, employee=make_employee(user=head), start_date=dt.date(2025, 1, 1)
    )
    client.force_login(head)

    response = client.get(
        reverse("reports:detail", args=["attendance"]),
        {"date_from": "2025-03-03", "date_to": "2025-03-07"},
    )

    assert response.status_code == 200
    codes = [row["employee_code"] for row in response.context["result"].rows]
    assert employee.employee_code not in codes


def test_a_rehire_inside_the_period_does_not_erase_the_termination(
    hr, working, hire, other_position
) -> None:
    """Dos vínculos en el período son dos filas, y la baja de en medio se cuenta.

    Antes se elegía **un** vínculo —el del cierre— y se descartaba el resto: la
    baja del 4 de marzo desaparecía del reporte de marzo y el pie decía «0 por
    terminar». Es justo lo que ADR-024 dice que no debe pasar.
    """
    employee = working()
    contract_services.terminate_contract(
        contract=contract_selectors.live_contract_of(employee.pk),
        termination_date=dt.date(2025, 3, 4),
        reason=TerminationReason.RESIGNATION,
        actor=None,
        request=None,
    )
    hire(employee=employee, start=dt.date(2025, 3, 6), on_position=other_position)

    result = services.build(slug="headcount", user=hr, filters=MARCH)

    rows = [row for row in result.rows if row["employee_code"] == employee.employee_code]
    assert len(rows) == 2, "hubo dos vínculos en el período: hay dos cosas que contar"
    assert {row["contract_end"] for row in rows} == {dt.date(2025, 3, 4), None}
    assert result.totals["contract_end"] == "1 por terminar"
    # Una persona, dos vínculos: el conteo de personas no se duplica.
    assert result.totals["employee_code"] == "1 persona"
    # Y cada fila lleva el puesto de **su** vínculo: el del primero se leyó el día
    # de la baja, el del segundo al cierre del período.
    puestos = {row["contract_end"]: row["position"] for row in rows}
    assert puestos == {dt.date(2025, 3, 4): "Desarrollador II", None: "Arquitecto"}


def test_a_fixed_term_that_ran_out_inside_the_period_reads_as_expired(hr, hire) -> None:
    """El estado sale de los hechos, no de si ya corrió el comando de vencimiento.

    `expire_contracts` marca el contrato como vencido cuando pasa su plazo. Si el
    reporte leía el estado materializado, el mismo período daba «Activo» antes de
    que el comando corriera y «Vencido» después, sin que cambiara ningún hecho.
    """
    contract = hire(
        start=dt.date(2025, 1, 1), contract_type="FIXED_TERM", end_date=dt.date(2025, 3, 5)
    )
    assert contract.status == "ACTIVE", "el escenario necesita que el comando no haya corrido"

    result = services.build(slug="headcount", user=hr, filters=MARCH)

    row = _row_of(result, contract.employee)
    assert row is not None
    assert row["contract_end"] == dt.date(2025, 3, 5)
    assert row["status"] == "Vencido"


def test_the_attendance_report_leaves_out_who_had_no_relationship(hr, working) -> None:
    """Una fila de ceros sobre alguien que no estaba no es un dato: es ruido.

    Y además ocupa sitio: las filas se recortan en un tope, así que el ruido puede
    desplazar a quien sí tiene datos.
    """
    past = working()
    future = working(start=dt.date(2026, 9, 1))

    result = services.build(slug="attendance", user=hr, filters=MARCH)

    codes = [row["employee_code"] for row in result.rows]
    assert past.employee_code in codes
    assert future.employee_code not in codes


def test_the_department_filter_does_not_change_who_counts_as_present(
    hr, working, department
) -> None:
    """Filtrar por área no debe cambiar **el criterio** de quién entra al reporte.

    Quien no tiene asignación en el período no tiene departamento, así que el
    filtro lo descartaba: poner el filtro aplicaba un requisito que el reporte sin
    filtro no aplicaba, y la lista se encogía por el motivo equivocado.
    """
    working()
    working(start=dt.date(2026, 9, 1))

    unfiltered = services.build(slug="attendance", user=hr, filters=MARCH)
    filtered = services.build(
        slug="attendance",
        user=hr,
        filters=Filters(date_from=MARCH.date_from, date_to=MARCH.date_to, department=department),
    )

    assert [row["employee_code"] for row in unfiltered.rows] == [
        row["employee_code"] for row in filtered.rows
    ]


def test_a_document_valid_in_the_period_is_not_marked_expired_today(
    hr, working, contract_type
) -> None:
    """La columna de estado se lee al cierre del período, como todo lo demás.

    Un documento vigente en marzo de 2025 que venció en junio salía «vencido» en
    el reporte de marzo, y el mismo período daba una respuesta distinta según el
    día en que se pidiera.
    """
    employee = working()
    document_services.upload_document(
        employee=employee,
        document_type=contract_type,
        upload=_upload_file("vigente-en-marzo"),
        title="Vigente en marzo, vencido hoy",
        issued_on=dt.date(2025, 1, 1),
        expires_on=dt.date(2025, 6, 30),
        actor=None,
        request=None,
    )

    result = services.build(slug="documents", user=hr, filters=MARCH)

    row = next(row for row in result.rows if row["title"] == "Vigente en marzo, vencido hoy")
    assert row["state"] == "vigente"


# --- El rango sí filtra el expediente ---------------------------------------- #


def test_the_documents_report_filters_by_the_period(hr, working, contract_type) -> None:
    """El rango tiene que filtrar filas, o es un campo que miente.

    Antes se listaba el expediente completo con cualquier rango: pedir una semana
    y pedir un año devolvían exactamente lo mismo.
    """
    employee = working()

    def _upload(title: str, *, issued=None, expires=None):
        return document_services.upload_document(
            employee=employee,
            document_type=contract_type,
            upload=_upload_file(title),
            title=title,
            issued_on=issued,
            expires_on=expires,
            actor=None,
            request=None,
        )

    _upload("Vence dentro del período", expires=dt.date(2025, 3, 5))
    _upload("Venció mucho antes", issued=dt.date(2023, 1, 1), expires=dt.date(2024, 1, 1))
    _upload("Se emitió después", issued=dt.date(2026, 1, 1))
    _upload("Sin fechas, siempre vigente")

    result = services.build(slug="documents", user=hr, filters=MARCH)

    titles = {row["title"] for row in result.rows}
    assert titles == {"Vence dentro del período", "Sin fechas, siempre vigente"}

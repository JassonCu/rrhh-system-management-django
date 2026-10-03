"""El costo de un reporte no debe crecer con la gente que entra en él.

No es una prueba de velocidad —esas no son fiables en CI— sino de **forma**: se
arma el mismo reporte con dos personas y con seis, y el número de consultas tiene
que ser el mismo. Si crece, alguien volvió a consultar dentro de un bucle, y eso
no se nota en una prueba con un empleado: se nota en producción con doscientos.

**La ventana rodea a hoy a propósito.** La primera versión de este archivo pedía
un período de 2025 mientras el escenario creaba las solicitudes de ausencia en el
futuro, así que el reporte de ausencias salía con **cero filas** y su bucle de
filas no se ejecutaba: la prueba pasaba igual con una consulta dentro del bucle.
De ahí que ahora cada caso compruebe también **cuántas filas** salieron: un bucle
que no se recorre no vigila nada.
"""

from __future__ import annotations

import datetime as dt

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.accounts.constants import Role
from apps.attendance import services as attendance_services
from apps.attendance.tests.conftest import at
from apps.documents import services as document_services
from apps.leave import services as leave_services
from apps.reports import services
from apps.reports.builders import Filters
from apps.reports.tests.conftest import PDF_BYTES

pytestmark = pytest.mark.django_db

TODAY = timezone.localdate()

#: Ventana alrededor de hoy, lo bastante ancha para que los cuatro reportes
#: tengan filas: la solicitud de ausencia del escenario cae dos semanas adelante.
WINDOW = Filters(date_from=TODAY - dt.timedelta(days=20), date_to=TODAY + dt.timedelta(days=20))

#: Presupuesto de consultas por reporte. Es holgado a propósito: lo que se vigila
#: es que **no crezca con la gente**, no el número exacto.
BUDGET = 30


@pytest.fixture
def hr(make_user):
    return make_user("rrhh.rendimiento@example.com", Role.HR_ADMIN)


@pytest.fixture
def crowd(working, contract_type, vacation, grant, ask):
    """Gente con asistencia, ausencias y expedientes **dentro de la ventana**."""

    def _crowd(size: int) -> list:
        people = []
        for index in range(size):
            employee = working()
            day = TODAY - dt.timedelta(days=index % 5 + 1)
            attendance_services.check_in(employee=employee, actor=None, request=None, at=at(day, 8))
            attendance_services.check_out(
                employee=employee, actor=None, request=None, at=at(day, 17)
            )
            grant(employee, vacation)
            leave_services.submit_request(
                leave_request=ask(employee, vacation), actor=employee.user, request=None
            )
            document_services.upload_document(
                employee=employee,
                document_type=contract_type,
                upload=_upload(f"doc-{index}-{size}"),
                title=f"Contrato {index}",
                issued_on=TODAY - dt.timedelta(days=30),
                expires_on=TODAY + dt.timedelta(days=5),
                actor=None,
                request=None,
            )
            people.append(employee)
        return people

    return _crowd


def _upload(tag: str) -> SimpleUploadedFile:
    return SimpleUploadedFile("doc.pdf", PDF_BYTES + tag.encode(), content_type="application/pdf")


def _cost(user, slug: str) -> tuple[int, int]:
    """Consultas y filas que cuesta armar el reporte. La primera vez se descarta.

    La primera construcción resuelve permisos y grupos del usuario, que Django
    memoriza: contarla mezclaría el costo del reporte con el de iniciar sesión.
    """
    services.build(slug=slug, user=user, filters=WINDOW)
    with CaptureQueriesContext(connection) as captured:
        result = services.build(slug=slug, user=user, filters=WINDOW)
    return len(captured.captured_queries), result.row_count


@pytest.mark.parametrize("slug", ["attendance", "leave", "headcount", "documents"])
def test_the_cost_of_a_report_does_not_grow_with_the_people_in_it(hr, crowd, slug) -> None:
    crowd(2)
    few, rows_few = _cost(hr, slug)

    crowd(4)  # seis en total
    many, rows_many = _cost(hr, slug)

    # Primero, que el reporte tenga filas y que crezcan: sin esto, la prueba
    # mediría el costo de un bucle que no se recorre.
    assert (rows_few, rows_many) == (2, 6), (
        f"el reporte «{slug}» salió con {rows_few} y {rows_many} filas: el escenario "
        "no está ejercitando el bucle de filas"
    )
    assert many == few, (
        f"el reporte «{slug}» cuesta {few} consultas con 2 personas y {many} con 6: "
        "hay una consulta dentro del bucle"
    )
    assert many <= BUDGET, (
        f"el reporte «{slug}» cuesta {many} consultas, por encima del presupuesto"
    )

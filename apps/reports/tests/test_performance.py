"""El costo de un reporte no debe crecer con la gente que entra en él.

No es una prueba de velocidad —esas no son fiables en CI— sino de **forma**: se
arma el mismo reporte con dos personas y con seis, y el número de consultas tiene
que ser el mismo. Si crece, alguien volvió a consultar dentro de un bucle, y eso
no se nota en una prueba con un empleado: se nota en producción con doscientos.
"""

from __future__ import annotations

import datetime as dt

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.accounts.constants import Role
from apps.attendance import services as attendance_services
from apps.attendance.tests.conftest import at
from apps.documents import services as document_services
from apps.leave import services as leave_services
from apps.reports import services
from apps.reports.builders import Filters
from apps.reports.tests.conftest import PDF_BYTES

pytestmark = pytest.mark.django_db

#: Un mes completo: el rango con el que alguien pide un reporte de verdad.
MONTH = Filters(date_from=dt.date(2025, 3, 1), date_to=dt.date(2025, 3, 31))

#: Presupuesto de consultas por reporte. Es holgado a propósito: lo que se vigila
#: es que **no crezca con la gente**, no el número exacto.
BUDGET = 30


@pytest.fixture
def hr(make_user):
    return make_user("rrhh.rendimiento@example.com", Role.HR_ADMIN)


def _cost(user, slug: str, people_count: int) -> int:
    """Consultas que cuesta armar el reporte. La primera vez se descarta.

    La primera construcción resuelve permisos y grupos del usuario, que Django
    memoriza: contarla mezclaría el costo del reporte con el de iniciar sesión.
    """
    services.build(slug=slug, user=user, filters=MONTH)
    with CaptureQueriesContext(connection) as captured:
        result = services.build(slug=slug, user=user, filters=MONTH)
    assert result.row_count >= people_count or slug != "headcount"
    return len(captured.captured_queries)


@pytest.fixture
def crowd(working, contract_type, vacation, grant, ask):
    """Gente con asistencia, ausencias y expedientes, para que haya qué contar."""

    def _crowd(size: int) -> list:
        people = []
        for index in range(size):
            employee = working()
            day = dt.date(2025, 3, 3) + dt.timedelta(days=index % 5)
            attendance_services.check_in(employee=employee, actor=None, request=None, at=at(day, 8))
            attendance_services.check_out(
                employee=employee, actor=None, request=None, at=at(day, 17)
            )
            grant(employee, vacation)
            leave_request = ask(employee, vacation)
            leave_services.submit_request(
                leave_request=leave_request, actor=employee.user, request=None
            )
            document_services.upload_document(
                employee=employee,
                document_type=contract_type,
                upload=_upload(f"doc-{index}"),
                title=f"Contrato {index}",
                issued_on=dt.date(2025, 1, 1),
                expires_on=dt.date(2025, 3, 20),
                actor=None,
                request=None,
            )
            people.append(employee)
        return people

    return _crowd


def _upload(tag: str):
    from django.core.files.uploadedfile import SimpleUploadedFile

    return SimpleUploadedFile("doc.pdf", PDF_BYTES + tag.encode(), content_type="application/pdf")


@pytest.mark.parametrize("slug", ["attendance", "leave", "headcount", "documents"])
def test_the_cost_of_a_report_does_not_grow_with_the_people_in_it(hr, crowd, slug) -> None:
    crowd(2)
    few = _cost(hr, slug, 2)

    crowd(4)  # seis en total
    many = _cost(hr, slug, 6)

    assert many == few, (
        f"el reporte «{slug}» cuesta {few} consultas con 2 personas y {many} con 6: "
        "hay una consulta dentro del bucle"
    )
    assert many <= BUDGET, (
        f"el reporte «{slug}» cuesta {many} consultas, por encima del presupuesto"
    )

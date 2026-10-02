"""El candado que serializa el saldo de una persona tiene que existir siempre.

RN-43 —aprobar no deja el saldo negativo— se sostiene sobre un bloqueo, no sobre
una restricción de la base: el saldo es la suma de un libro, y eso no cabe en un
`CheckConstraint`. Un bloqueo que a veces no bloquea nada es peor que ninguno,
porque la regla parece cubierta.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from apps.employees.models import Employee
from apps.leave import services
from apps.leave.models import LeaveRequest


def _tables_locked(queries) -> set[str]:
    """Tablas que la consulta bloquea, según el motor.

    En PostgreSQL se reconocen por el `FOR UPDATE`. SQLite no lo soporta y Django
    omite la cláusula, así que ahí solo puede verificarse que la consulta se hizo:
    el `SELECT` sobre la fila correcta es la misma consulta, con o sin candado.
    """
    supports = connection.features.has_select_for_update
    return {
        table
        for table in (Employee._meta.db_table, LeaveRequest._meta.db_table)
        for query in queries
        if table in query["sql"]
        and query["sql"].lstrip().upper().startswith("SELECT")
        and (not supports or "FOR UPDATE" in query["sql"].upper())
    }


@pytest.mark.security
def test_the_lock_reaches_a_row_that_always_exists(working) -> None:
    """Sin solicitudes, bloquear «las solicitudes de la persona» no bloquea nada.

    Es el caso del ajuste de saldo: no apunta a ninguna solicitud. Si el candado
    fuera solo sobre ellas, un ajuste de -5 sin confirmar y una aprobación
    simultánea pasarían cada uno su chequeo y dejarían el saldo en negativo.
    """
    employee = working()
    assert not LeaveRequest.objects.filter(employee=employee).exists()

    with transaction.atomic(), CaptureQueriesContext(connection) as captured:
        services._lock_leave_of(employee.pk)

    assert Employee._meta.db_table in _tables_locked(captured.captured_queries)


@pytest.mark.security
def test_adjusting_a_balance_takes_that_lock(working, vacation) -> None:
    """El ajuste comparte el candado con la aprobación, o no se serializan."""
    employee = working()

    with CaptureQueriesContext(connection) as captured:
        services.adjust_balance(
            employee=employee,
            leave_type=vacation,
            days=Decimal("-5"),
            note="Corrección de un traspaso mal cargado",
            actor=None,
            request=None,
        )

    assert Employee._meta.db_table in _tables_locked(captured.captured_queries)


@pytest.mark.security
def test_submitting_and_approving_take_the_same_lock(working, vacation, grant, ask) -> None:
    """Las tres operaciones que mueven el saldo tienen que encontrarse en la misma fila."""
    employee = working()
    grant(employee, vacation)
    leave_request = ask(employee, vacation)

    with CaptureQueriesContext(connection) as captured:
        services.submit_request(leave_request=leave_request, actor=employee.user, request=None)

    locked = _tables_locked(captured.captured_queries)
    assert Employee._meta.db_table in locked
    assert LeaveRequest._meta.db_table in locked

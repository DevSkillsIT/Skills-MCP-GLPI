"""Triagem automatica: o update de chamado grava titulo, categoria, tipo e urgencia.

Origem (10/11/2026): a triagem automatica reclassifica o chamado novo. O esquema
publicado nao tinha category_id/urgency/type e o update descartava o tipo em silencio.
"""
from unittest.mock import AsyncMock, patch

import pytest

from src.handlers import MCPHandler
from src.models.exceptions import ValidationError
from src.security.idempotency import (
    IdempotencyStore,
    MemoryIdempotencyBackend,
    reset_idempotency_store,
    set_idempotency_store,
)
from src.security.write_policy import (
    PROFILE_ADMINISTRATOR,
    WritePolicy,
    reset_write_policy,
    set_write_policy,
)

TICKETS = "glpi_manage_ticket_operations"
CLIENT = "src.services.glpi_client.glpi_client"


@pytest.fixture(autouse=True)
def _isolated():
    reset_write_policy()
    set_write_policy(WritePolicy(env=PROFILE_ADMINISTRATOR.as_environment()))
    set_idempotency_store(IdempotencyStore(backend=MemoryIdempotencyBackend()))
    yield
    reset_write_policy()
    reset_idempotency_store()


@pytest.fixture
def handler():
    return MCPHandler()


def test_schema_publica_campos_da_triagem(handler):
    props = handler.tools[TICKETS]["input_schema"]["properties"]
    assert props["type"]["enum"] == ["incident", "request"]
    assert props["category_id"]["type"] == "integer"
    assert props["urgency"]["maximum"] == 5


@pytest.mark.parametrize("value,code", [("incident", 1), ("request", 2)])
async def test_tipo_vira_codigo_do_glpi(handler, value, code):
    update = AsyncMock(return_value={"id": 5})
    with patch("src.tools.consolidated_tickets.ticket_service.update_ticket", update):
        await handler.handle_call_tool(TICKETS, {
            "action": "update", "ticket_id": 5, "type": value, "category_id": 201})
    assert update.await_args.kwargs["type"] == code
    assert update.await_args.kwargs["category_id"] == 201


async def test_tipo_desconhecido_e_recusado(handler):
    update = AsyncMock()
    with patch("src.tools.consolidated_tickets.ticket_service.update_ticket", update):
        with pytest.raises(ValidationError):
            await handler.handle_call_tool(TICKETS, {
                "action": "update", "ticket_id": 5, "type": "change"})
    update.assert_not_awaited()


async def test_servico_grava_colunas_do_glpi():
    from src.services.ticket_service import ticket_service
    put = AsyncMock(return_value={})
    with patch(f"{CLIENT}.put", put), \
            patch.object(ticket_service, "get_ticket", AsyncMock(return_value={"id": 5})):
        await ticket_service.update_ticket(5, title="Novo", type=2, category_id=201, urgency=4)
    sent = put.await_args.kwargs.get("data") or put.await_args.args[1]
    assert sent == {"name": "Novo", "type": 2, "itilcategories_id": 201, "urgency": 4}

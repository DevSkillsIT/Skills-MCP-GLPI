"""
MCP Handlers - Conforme SPEC.md seção 4.2
Integração das 48 tools MCP em handlers centralizados
Roteamento JSON-RPC 2.0 para execução das tools
"""

from typing import Dict, Any, List, Optional, Tuple
import json
import re
from datetime import datetime

# SPEC-GLPI-ENHANCE-001/F04: Consolidated tools
from src.tools.consolidated_tickets import search_tickets, manage_tickets, manage_ai_analysis
from src.tools.consolidated_itil import search_itil_records, manage_itil_records
from src.tools.consolidated_search import search_records
from src.tools.consolidated_assets import search_assets, manage_assets
from src.tools.consolidated_admin import search_admin, manage_admin
from src.tools.consolidated_webhooks import search_webhooks, manage_webhooks
from src.tools.bridge_tools import bridge_tools
from src.services.kb_search.handler import search_knowledge_unified as kb_search_unified
from src.models.exceptions import (
    GLPIError,
    NotFoundError,
    ValidationError,
    SimilarityError,
    MethodNotFoundError,
    InvalidRequestError,
    HTTP_TO_JSONRPC,
)
from src.config.settings import settings
from src.utils.helpers import logger
from src.formatters.response_formatter import format_tool_response
from src.security.idempotency import get_idempotency_store
from src.security.write_policy import get_write_policy, resolve_operation


# Names that mean the same parameter across sibling tools.
#
# @MX:ANCHOR: every tool answers to every spelling in these groups.
# @MX:REASON: four sibling search tools each named the "what am I searching"
# parameter differently -- `record_type` (ITIL), `resource` (admin),
# `asset_type` (assets), `itemtype` (free criteria). A caller that learns one
# from a successful call sends it to the next tool and gets
# `search_admin() got an unexpected keyword argument 'record_type'` -- a
# TypeError surfaced as a tool failure, which reads as "the GLPI service is
# down" rather than "you spelled the parameter differently". Measured: that is
# exactly the failure this cost us.
#
# `name` is deliberately absent from the free-text group: on the manage_* tools
# it is the record's own name, a value being written, not a search term.
_ARGUMENT_ALIASES: Tuple[frozenset, ...] = (
    frozenset({"record_type", "resource", "asset_type", "itemtype", "item_type"}),
    frozenset({"query", "search", "search_text", "text", "q"}),
    frozenset({"limit", "max_results", "page_size"}),
)


_UNEXPECTED_KWARG = re.compile(r"unexpected keyword argument '([^']+)'")


def tool_error_result(text: str) -> Dict[str, Any]:
    """Result of a tool that ran and failed: MCP ``isError`` with readable text."""
    return {"content": [{"type": "text", "text": text}], "isError": True}


def describe_failure(exc: GLPIError) -> str:
    """Error text an agent can act on: says WHICH item or parameter failed.

    ``NotFoundError`` only carries "Ticket not found" in its message; the id lives in
    ``details``. Without it the agent cannot tell which of several calls failed.
    """
    msg = exc.message
    details = exc.details or {}
    ident = details.get("identifier")
    if ident and str(ident) not in msg:
        resource = details.get("resource")
        msg = f"{msg}: {resource} {ident}" if resource else f"{msg}: {ident}"
    field = details.get("field")
    if field and field not in msg:
        msg = f"{msg} (parametro '{field}')"
    return msg


def _normalize_argument_aliases(
    tool_name: str,
    arguments: Dict[str, Any],
    schema: Dict[str, Any],
) -> Dict[str, Any]:
    """Rename argument synonyms to the name this tool actually declares.

    The canonical name is read from the tool's own schema rather than a table,
    so a tool that renames a parameter keeps working without anyone maintaining
    a second list. A group is only applied when the tool declares exactly one of
    its names -- otherwise the caller's spelling is already unambiguous, or the
    rename would have to guess between two real parameters.
    """
    if not isinstance(arguments, dict) or not arguments:
        return arguments

    properties = (schema or {}).get("properties") or {}
    if not properties:
        return arguments

    normalized = dict(arguments)
    for group in _ARGUMENT_ALIASES:
        declared = [name for name in properties if name in group]
        if len(declared) != 1:
            continue
        canonical = declared[0]
        if canonical in normalized:
            continue
        for supplied in list(normalized):
            if supplied in group and supplied != canonical:
                normalized[canonical] = normalized.pop(supplied)
                logger.info(
                    f"{tool_name}: argumento '{supplied}' interpretado como "
                    f"'{canonical}'"
                )
                break

    return normalized


class MCPHandler:
    """
    Handler principal para protocolo MCP (Model Context Protocol).
    Implementa JSON-RPC 2.0 conforme SPEC.md
    """

    def __init__(self):
        """Inicializa handler MCP."""
        self.tools = self._register_tools()

        logger.info(f"MCPHandler initialized with {len(self.tools)} tools")

    def _register_tools(self) -> Dict[str, Any]:
        """
        SPEC-GLPI-ENHANCE-001/F04: Registra 14 consolidated tools com annotations.
        Consolidação: 68 tools originais → 14 tools (9 core + 4 bridge + 1 knowledge).
        """
        tools = {}

        # SPEC-GLPI-ENHANCE-001/F03+F04 + DIRETRIZES-OBRIGATORIAS-MCP-TOOLS-NOMENCLATURA
        # Names: 30-48 chars, {MCP_ID}_{verb}_{resource}, English
        # Descriptions: pt-BR, 250-400 chars, [SUBSTANTIVO-CHAVE]+[QUANDO]+[RETORNO], GLPI 2x, 2-4 synonyms
        CONSOLIDATED_TOOLS = [
            # === TICKETS (3 tools) ===
            {
                "name": "glpi_search_helpdesk_tickets",  # 28 chars
                "description": (
                    "Chamados, tickets, incidentes, requisicoes e solicitacoes de helpdesk no GLPI — listagem e busca textual "
                    "com filtros por status, prioridade, urgencia, tecnico atribuido, grupo atribuido, solicitante, categoria "
                    "e periodo. Use para 'chamados de hoje', 'tickets abertos', 'chamados do grupo Infraestrutura', 'chamados "
                    "atribuidos ao Joao', 'urgentes da categoria Rede'. Aceita ordenacao via sort_by/order. IMPORTANTE: o token "
                    "MCP ja fixa o cliente/tenant no GLPI, NAO preencha entity_id nem entity_name (so use para sub-entidade). "
                    "Sem parametros, retorna os 10 chamados mais recentes. Retorna tabela Markdown paginada. Somente leitura."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string", "description": "Status do chamado no GLPI. Valores: new (novo), assigned (atribuido), planned (planejado), pending (pendente), solved (solucionado), closed (fechado). Para 'chamados abertos' use new OU omita para pegar todos os estados.", "enum": ["new", "assigned", "planned", "pending", "solved", "closed"]},
                        "priority": {"type": "integer", "description": "Prioridade do chamado. Valores: 1 (muito baixa), 2 (baixa), 3 (media), 4 (alta), 5 (muito alta), 6 (maior)", "minimum": 1, "maximum": 6},
                        "query": {"type": "string", "description": "Texto para busca em titulo e conteudo (minimo 2 caracteres). Omita para listagem sem busca textual."},
                        "date_after": {"type": "string", "description": "Data de criacao a partir de. Aceita YYYY-MM-DD, DD/MM/YYYY, ISO com hora, ou palavras 'hoje'/'today'/'ontem'/'yesterday'/'amanha'/'tomorrow'. Para 'chamados de hoje' use 'hoje' (ou a data atual) em date_after E date_before."},
                        "date_before": {"type": "string", "description": "Data de criacao ate. Aceita YYYY-MM-DD, DD/MM/YYYY, ISO com hora, ou palavras 'hoje'/'today'/'ontem'/'yesterday'/'amanha'/'tomorrow'. Para 'chamados de hoje' use 'hoje' em date_after E date_before."},
                        "urgency": {"type": "integer", "description": "Urgencia do chamado no GLPI — eixo DISTINTO de prioridade (no GLPI a prioridade e derivada de urgencia + impacto). Valores: 1 (muito baixa) a 5 (muito alta). Use para 'chamados urgentes'.", "minimum": 1, "maximum": 5},
                        "assigned_tech": {"type": "string", "description": "Tecnico atribuido ao chamado no GLPI. Aceita o NOME (busca parcial, ex: 'Joao') ou o ID numerico do usuario. Use para 'chamados do fulano', 'o que esta atribuido ao X'."},
                        "assigned_group": {"type": "string", "description": "Grupo tecnico atribuido ao chamado no GLPI. Aceita o NOME (busca parcial, ex: 'Infraestrutura') ou o ID numerico do grupo. Use para 'chamados do time X', 'fila do grupo Y'."},
                        "requester": {"type": "string", "description": "Solicitante que abriu o chamado no GLPI. Aceita o NOME (busca parcial) ou o ID numerico do usuario. Use para 'chamados abertos pelo fulano'."},
                        "category": {"type": "string", "description": "Categoria ITIL do chamado no GLPI. Aceita o NOME (busca parcial, ex: 'Rede') ou o ID numerico da categoria."},
                        "open_only": {"type": "boolean", "description": "Se true, retorna apenas chamados em aberto (exclui solucionados e fechados). Ignorado quando status e informado, pois status e mais especifico.", "default": False},
                        "sort_by": {"type": "string", "description": "Campo de ordenacao no GLPI. Padrao: date_mod (ultima atualizacao). Use date para ordenar por abertura ('chamados mais antigos primeiro' = sort_by=date + order=asc).", "enum": ["date", "date_mod", "priority", "urgency", "status", "name", "category", "solvedate", "closedate"]},
                        "order": {"type": "string", "description": "Direcao da ordenacao. asc (crescente, mais antigos/menores primeiro) ou desc (decrescente, padrao).", "enum": ["asc", "desc"], "default": "desc"},
                        "entity_id": {"type": "integer", "description": "OPCIONAL — Token ja fixa tenant. So preencha para filtrar UMA sub-entidade especifica dentro do cliente. ID numerico da entidade no GLPI."},
                        "entity_name": {"type": "string", "description": "OPCIONAL — Token ja fixa tenant. So preencha para filtrar UMA sub-entidade pelo nome (ex: nome de uma filial). Nao use o nome do cliente principal."},
                        "limit": {"type": "integer", "description": "Quantidade maxima de resultados (padrao: 10, maximo: 50)", "minimum": 1, "maximum": 50, "default": 10},
                        "offset": {"type": "integer", "description": "Deslocamento para paginacao (padrao: 0)", "minimum": 0, "default": 0},
                    },
                },
                "handler": search_tickets,
                "category": "tickets",
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
            },
            {
                "name": "glpi_manage_ticket_operations",  # 33 chars
                "description": (
                    "Chamados, tickets, incidentes e requisicoes no GLPI — operacoes sobre UM chamado: abertura, consulta, "
                    "atualizacao, atribuicao a tecnico ou a grupo, resolucao, fechamento, comentarios, tarefas, aprovacoes, "
                    "anexos, vinculo entre chamados e linha do tempo completa. Use action no GLPI: get, get_by_number, create, "
                    "update, delete, assign, assign_group, close, resolve, add_followup, add_task, add_document, link_tickets, "
                    "request_validation, answer_validation, get_timeline, get_tasks, get_validations, get_followups, "
                    "get_history, get_stats, find_similar. Para LISTAR use glpi_search_helpdesk_tickets. Retorna Markdown."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "description": "Operacao a executar no GLPI. Consulta: get (detalhe), get_by_number (por numero), get_followups (comentarios), get_history (auditoria), get_stats (estatisticas), get_timeline (linha do tempo completa: comentarios + tarefas + solucoes + aprovacoes), get_tasks (tarefas), get_validations (aprovacoes), find_similar (chamados parecidos). Escrita: create, update, delete, assign (tecnico), assign_group (grupo/equipe), close, resolve, add_followup (comentar), add_task (tarefa), add_document (anexar arquivo), link_tickets (vincular chamados), request_validation (pedir aprovacao), answer_validation (aprovar ou recusar).", "enum": ["get", "get_by_number", "create", "update", "delete", "assign", "assign_group", "close", "resolve", "add_followup", "get_followups", "get_history", "get_stats", "find_similar", "get_timeline", "add_task", "get_tasks", "request_validation", "answer_validation", "get_validations", "link_tickets", "add_document"]},
                        "ticket_id": {"type": "integer", "description": "ID do chamado no GLPI (obrigatorio para get, update, delete, assign, close, resolve, add_followup, get_followups, get_history)"},
                        "title": {"type": "string", "description": "Titulo do chamado (obrigatorio para create)"},
                        "description": {"type": "string", "description": "Descricao detalhada do problema (obrigatorio para create). Formatacao: o GLPI guarda este campo como HTML — use <br>, <p>, <strong>, <ul><li> para formatar. Markdown (**negrito**) NAO e interpretado e aparece literal. Aspas, & e acentos podem ser escritos normalmente."},
                        "content": {"type": "string", "description": "Conteudo do acompanhamento (obrigatorio para add_followup). Formatacao: o GLPI guarda este campo como HTML — use <br>, <p>, <strong>, <ul><li> para formatar. Markdown (**negrito**) NAO e interpretado e aparece literal. Aspas, & e acentos podem ser escritos normalmente."},
                        "status": {"type": "string", "description": "Novo status. Valores: new (novo), assigned (atribuido), planned (planejado), pending (pendente), solved (solucionado), closed (fechado)", "enum": ["new", "assigned", "planned", "pending", "solved", "closed"]},
                        "priority": {"type": "integer", "description": "Prioridade. Valores: 1 (muito baixa) a 5 (muito alta), 6 (maior)", "minimum": 1, "maximum": 6},
                        "urgency": {"type": "integer", "description": "Urgencia do chamado (create e update): 1 (muito baixa) a 5 (muito alta). Padrao no create: 3. Eixo distinto de priority.", "minimum": 1, "maximum": 5},
                        "type": {"type": "string", "description": "Tipo do chamado (create e update). Valores: incident (incidente, padrao no create), request (requisicao).", "enum": ["incident", "request"]},
                        "category_id": {"type": "integer", "description": "ID da categoria ITIL do chamado (create e update)."},
                        "entity_id": {"type": "integer", "description": "OPCIONAL — Token ja fixa tenant. So preencha em create/get_stats para sub-entidade especifica. ID numerico no GLPI."},
                        "entity_name": {"type": "string", "description": "OPCIONAL — Token ja fixa tenant. So preencha em create/get_stats para sub-entidade especifica (resolvido automaticamente)."},
                        "user_id": {"type": "integer", "description": "ID do tecnico para atribuicao (obrigatorio para assign)"},
                        "solution": {"type": "string", "description": "Texto da solucao tecnica (obrigatorio para resolve e close). Formatacao: o GLPI guarda este campo como HTML — use <br>, <p>, <strong>, <ul><li> para formatar. Markdown (**negrito**) NAO e interpretado e aparece literal. Aspas, & e acentos podem ser escritos normalmente."},
                        "ticket_number": {"type": "string", "description": "Numero do chamado como string (para get_by_number)"},
                        "threshold": {"type": "number", "description": "Limite de similaridade 0.0-1.0 para find_similar. Padrao: 0.3", "minimum": 0, "maximum": 1, "default": 0.3},
                        "max_results": {"type": "integer", "description": "Numero maximo de tickets similares retornados para find_similar. Padrao: 10", "minimum": 1, "maximum": 50, "default": 10},
                        "date_from": {"type": "string", "description": "Data inicial para get_stats. Aceita YYYY-MM-DD, DD/MM/YYYY ou palavras 'hoje'/'ontem'/'amanha'."},
                        "date_to": {"type": "string", "description": "Data final para get_stats. Aceita YYYY-MM-DD, DD/MM/YYYY ou palavras 'hoje'/'ontem'/'amanha'."},
                        "is_private": {"type": "boolean", "description": "Se true, o acompanhamento ou a tarefa fica visivel apenas para tecnicos, nao para o solicitante. Padrao: false", "default": False},
                        "actiontime": {"type": "integer", "description": "Duracao prevista da tarefa em SEGUNDOS (para add_task). Ex: 3600 = 1 hora, 1800 = 30 minutos.", "minimum": 0},
                        "task_category_id": {"type": "integer", "description": "ID da categoria da tarefa no GLPI (opcional em add_task)."},
                        "approver": {"type": "string", "description": "Aprovador da validacao (obrigatorio em request_validation). Aceita NOME/login do usuario ou o ID numerico. Nome ambiguo e recusado com a lista de candidatos."},
                        "validation_id": {"type": "integer", "description": "ID da aprovacao no GLPI (para answer_validation). Se omitido e houver apenas UMA aprovacao pendente no chamado, ela e resolvida automaticamente."},
                        "validation_status": {"type": "string", "description": "Resposta da aprovacao (obrigatorio em answer_validation). Valores: aprovado ou recusado. Ao recusar, o campo comment e obrigatorio.", "enum": ["aprovado", "recusado"]},
                        "comment": {"type": "string", "description": "Comentario da aprovacao. Obrigatorio ao recusar uma validacao."},
                        "group": {"type": "string", "description": "Grupo/equipe a atribuir ao chamado (obrigatorio em assign_group). Aceita NOME (ex: 'Infraestrutura') ou ID numerico. Nome ambiguo e recusado com a lista de candidatos."},
                        "group_type": {"type": "string", "description": "Papel do grupo no chamado do GLPI. Valores: assigned (atribuido, padrao), requester (solicitante), observer (observador).", "enum": ["assigned", "requester", "observer"], "default": "assigned"},
                        "linked_ticket_id": {"type": "integer", "description": "ID do outro chamado a vincular (obrigatorio em link_tickets)."},
                        "link_type": {"type": "string", "description": "Tipo do vinculo entre chamados no GLPI. Valores: link (relacionado, padrao), duplicate (duplicado), son (filho), parent (pai).", "enum": ["link", "duplicate", "son", "parent"], "default": "link"},
                        "file_path": {"type": "string", "description": "Caminho do arquivo NO SERVIDOR a anexar ao chamado (para add_document). Alternativa: envie file_base64 + file_name. Limite de 25 MB."},
                        "file_base64": {"type": "string", "description": "Conteudo do arquivo codificado em base64 (para add_document, quando nao houver caminho no servidor). Exige file_name."},
                        "file_name": {"type": "string", "description": "Nome do arquivo com extensao (obrigatorio quando usar file_base64). A extensao define o tipo MIME enviado ao GLPI."},
                        "document_title": {"type": "string", "description": "Titulo do documento no GLPI. Padrao: o proprio nome do arquivo."},
                        "limit": {"type": "integer", "description": "Quantidade maxima de eventos retornados em get_timeline (padrao 100, mantem os mais recentes).", "minimum": 1, "maximum": 200, "default": 100},
                        "confirmation_token": {"type": "string", "description": "Token de confirmacao exigido para operacoes destrutivas quando o safety guard esta ativo."},
                        "reason": {"type": "string", "description": "Motivo da operacao destrutiva (minimo 10 caracteres) quando o safety guard esta ativo."},
                    },
                    "required": ["action"],
                },
                "handler": manage_tickets,
                "category": "tickets",
                "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
            },
            {
                "name": "glpi_manage_ticket_ai_analysis",  # 34 chars
                "description": (
                    "Analise por IA de chamados, tickets e incidentes do GLPI — orquestra job assincrono que categoriza, "
                    "prioriza e sugere solucao baseada no historico. Fluxo em 3 passos: 1) action=trigger com ticket_id "
                    "dispara o job e retorna job_id; 2) action=get_result com job_id consulta o resultado quando pronto; "
                    "3) action=publish com job_id e response publica a resposta no chamado do GLPI. Sempre comece em trigger. "
                    "Retorna Markdown."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "description": "Etapa do fluxo de analise IA no GLPI. Valores: trigger (passo 1: dispara o job a partir do ticket_id), get_result (passo 2: consulta resultado usando job_id), publish (passo 3: publica resposta IA usando job_id e response)", "enum": ["trigger", "get_result", "publish"]},
                        "ticket_id": {"type": "integer", "description": "ID do chamado a analisar no GLPI (obrigatorio para trigger)"},
                        "job_id": {"type": "string", "description": "ID do job retornado pelo passo trigger (obrigatorio para get_result e publish)"},
                        "response": {"type": "object", "description": "Payload da resposta IA a publicar no chamado (obrigatorio para publish; normalmente vem do get_result)"},
                    },
                    "required": ["action"],
                },
                "handler": manage_ai_analysis,
                "category": "tickets",
                "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
            },
            # === ASSETS (2 tools) ===
            {
                "name": "glpi_search_asset_inventory",  # 31 chars
                "description": (
                    "Ativos, equipamentos, patrimonio e inventario de TI no GLPI — busca por computadores, monitores, impressoras, "
                    "software, dispositivos de rede, reservas e estatisticas. Use scope para filtrar tipo de busca no GLPI. "
                    "Aceita filtro por responsavel (assigned_user, por nome ou id) e ordenacao via sort_by/order. "
                    "IMPORTANTE: o token MCP ja fixa o cliente/tenant — NAO preencha entity_id nem entity_name (so use para "
                    "filtrar sub-entidade especifica). Sem parametros, retorna inventario completo do cliente. Retorna tabela "
                    "Markdown paginada. Consulta somente leitura."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "scope": {"type": "string", "description": "Escopo da busca no GLPI. Valores: all (todos os ativos), computers (computadores), monitors (monitores), software (programas), devices (dispositivos de rede/telefone), reservations (reservas ativas), reservable (itens reservaveis), stats (estatisticas)", "enum": ["all", "computers", "monitors", "software", "devices", "reservations", "reservable", "stats"], "default": "all"},
                        "asset_type": {"type": "string", "description": "Tipo de ativo no GLPI. Valores: Computer, Monitor, Printer, NetworkEquipment, Phone, Peripheral", "enum": ["Computer", "Monitor", "Printer", "NetworkEquipment", "Phone", "Peripheral"]},
                        "query": {"type": "string", "description": "Texto para busca por nome, serial ou usuario vinculado"},
                        "assigned_user": {"type": "string", "description": "Responsavel pelo ativo no GLPI (usuario vinculado ao equipamento). Aceita o NOME (busca parcial, ex: 'Joao') ou o ID numerico do usuario. Use para 'quais equipamentos estao com o fulano', 'notebook do X'. Nao se aplica a scope=software."},
                        "status": {"type": "string", "description": "Situacao do ativo no GLPI (states_id). Aceita o ID numerico do estado. Use para 'equipamentos em estoque', 'maquinas em uso', 'itens em manutencao'."},
                        "location_id": {"type": "integer", "description": "ID da localizacao no GLPI. Use para 'equipamentos da filial X', 'maquinas do andar Y'."},
                        "manufacturer_id": {"type": "integer", "description": "ID do fabricante no GLPI. Use para 'quantos equipamentos Dell temos', 'impressoras da marca X'."},
                        "user_id": {"type": "integer", "description": "ID numerico do usuario vinculado ao ativo. Prefira assigned_user, que tambem aceita o nome."},
                        "sort_by": {"type": "string", "description": "Campo de ordenacao no GLPI. Padrao do GLPI quando omitido. Use name para ordem alfabetica, date_mod para 'equipamentos alterados recentemente' (com order=desc), status para agrupar por situacao.", "enum": ["name", "id", "serial", "location", "manufacturer", "model", "status", "user", "date_mod"]},
                        "order": {"type": "string", "description": "Direcao da ordenacao. asc (crescente, A-Z ou mais antigos primeiro) ou desc (decrescente, Z-A ou mais recentes primeiro). Sem sort_by, aplica a direcao ao nome do ativo.", "enum": ["asc", "desc"]},
                        "entity_id": {"type": "integer", "description": "OPCIONAL — Token ja fixa tenant. So preencha para filtrar UMA sub-entidade especifica. ID numerico no GLPI."},
                        "entity_name": {"type": "string", "description": "OPCIONAL — Token ja fixa tenant. So preencha para filtrar UMA sub-entidade pelo nome."},
                        "limit": {"type": "integer", "description": "Quantidade maxima de resultados (padrao: 10, maximo: 50)", "minimum": 1, "maximum": 50, "default": 10},
                        "offset": {"type": "integer", "description": "Deslocamento para paginacao (padrao: 0)", "minimum": 0, "default": 0},
                    },
                },
                "handler": search_assets,
                "category": "assets",
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
            },
            {
                "name": "glpi_manage_asset_operations",  # 32 chars
                "description": (
                    "Ativos, equipamentos e patrimonio no GLPI — operacoes sobre UM ativo especifico: cadastro, consulta "
                    "detalhada, atualizacao, exclusao e gerenciamento de reservas. Use action no GLPI: get, get_details, "
                    "create, update, delete, get_reservations, create_reservation, update_reservation. Para LISTAR ativos "
                    "use glpi_search_asset_inventory. Token ja fixa tenant — nao passe entity em operacoes basicas. Retorna Markdown."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "description": "Operacao sobre ativo no GLPI. Valores: get (detalhes basicos), get_details (detalhes com hardware), create (cadastrar), update (atualizar), delete (excluir), get_reservations (ver reservas), create_reservation (reservar), update_reservation (alterar reserva)", "enum": ["get", "get_details", "create", "update", "delete", "get_reservations", "create_reservation", "update_reservation"]},
                        "asset_type": {"type": "string", "description": "Tipo de ativo no GLPI. Valores: Computer, Monitor, Printer, NetworkEquipment, Phone, Peripheral", "enum": ["Computer", "Monitor", "Printer", "NetworkEquipment", "Phone", "Peripheral"]},
                        "asset_id": {"type": "integer", "description": "ID do ativo no GLPI (obrigatorio para get, get_details, update, delete, get_reservations, create_reservation)"},
                        "name": {"type": "string", "description": "Nome do ativo (obrigatorio para create)"},
                        "serial_number": {"type": "string", "description": "Numero de serie do equipamento"},
                        "user_id": {"type": "integer", "description": "ID do usuario para a reserva (obrigatorio para create_reservation)"},
                        "date_start": {"type": "string", "description": "Inicio da reserva 'YYYY-MM-DD HH:MM:SS' (obrigatorio para create_reservation)"},
                        "date_end": {"type": "string", "description": "Fim da reserva 'YYYY-MM-DD HH:MM:SS' (obrigatorio para create_reservation)"},
                        "reservation_id": {"type": "integer", "description": "ID da reserva existente (obrigatorio para update_reservation)"},
                        "comment": {"type": "string", "description": "Comentario opcional da reserva"},
                    },
                    "required": ["action"],
                },
                "handler": manage_assets,
                "category": "assets",
                "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
            },
            # === ADMIN (2 tools) ===
            {
                "name": "glpi_search_admin_resources",  # 31 chars
                "description": (
                    "Usuarios, colaboradores, tecnicos, grupos, equipes, entidades e localizacoes no GLPI — busca unificada de "
                    "recursos administrativos com filtro por nome, login, email e entidade. Use resource para selecionar: users, "
                    "groups, entities, locations. Aceita ordenacao via sort_by/order. Use para 'quem e o tecnico X', 'listar "
                    "usuarios do cliente', 'quais grupos existem'. IMPORTANTE: o token MCP ja fixa o cliente/tenant no GLPI — NAO "
                    "preencha entity_id nem entity_name (so use para sub-entidade). Retorna tabela Markdown. Somente leitura."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "resource": {"type": "string", "description": "Tipo de recurso administrativo no GLPI. Valores: users (usuarios/tecnicos), groups (grupos/equipes), entities (entidades/clientes), locations (localizacoes/escritorios)", "enum": ["users", "groups", "entities", "locations"], "default": "users"},
                        "query": {"type": "string", "description": "Texto para busca por nome, sobrenome, email ou login (aplica-se a users)"},
                        "sort_by": {"type": "string", "description": "Campo de ordenacao no GLPI. Padrao do GLPI quando omitido. Use name para ordem alfabetica, date_creation com order=desc para 'usuarios cadastrados recentemente', last_login para 'quem entrou por ultimo' (so users). Campo que o recurso nao possui cai no nome.", "enum": ["name", "id", "email", "firstname", "realname", "comment", "entity", "location", "date_mod", "date_creation", "last_login"]},
                        "order": {"type": "string", "description": "Direcao da ordenacao. asc (crescente, A-Z ou mais antigos primeiro) ou desc (decrescente, Z-A ou mais recentes primeiro). Sem sort_by, aplica a direcao ao nome do recurso.", "enum": ["asc", "desc"]},
                        "entity_id": {"type": "integer", "description": "OPCIONAL — Token ja fixa tenant. So preencha para filtrar usuarios/recursos de UMA sub-entidade especifica."},
                        "entity_name": {"type": "string", "description": "OPCIONAL — Token ja fixa tenant. So preencha para filtrar pelo nome de UMA sub-entidade."},
                        "limit": {"type": "integer", "description": "Quantidade maxima de resultados (padrao: 10, maximo: 50)", "minimum": 1, "maximum": 50, "default": 10},
                        "offset": {"type": "integer", "description": "Deslocamento para paginacao (padrao: 0)", "minimum": 0, "default": 0},
                    },
                },
                "handler": search_admin,
                "category": "admin",
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
            },
            {
                "name": "glpi_manage_admin_resources",  # 31 chars
                "description": (
                    "Usuarios, colaboradores, grupos, entidades e localizacoes no GLPI — operacoes sobre UM recurso "
                    "administrativo especifico: cadastro, consulta detalhada, atualizacao e exclusao. Use resource + action "
                    "no GLPI: get (detalhe), create (cadastrar), update (atualizar), delete (excluir). Para LISTAR use "
                    "glpi_search_admin_resources. Token ja fixa tenant — nao passe entity em operacoes basicas. Retorna Markdown."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "resource": {"type": "string", "description": "Tipo de recurso administrativo no GLPI. Valores: users (usuarios), groups (grupos), entities (entidades), locations (localizacoes)", "enum": ["users", "groups", "entities", "locations"]},
                        "action": {"type": "string", "description": "Operacao a executar no GLPI. Valores: get (consultar detalhes), create (cadastrar novo), update (atualizar existente), delete (excluir)", "enum": ["get", "create", "update", "delete"]},
                        "resource_id": {"type": "integer", "description": "ID do recurso no GLPI (obrigatorio para get, update, delete)"},
                        "name": {"type": "string", "description": "Nome/login (obrigatorio para create de users e groups)"},
                        "email": {"type": "string", "description": "Email do usuario (para create/update de users)"},
                    },
                    "required": ["resource", "action"],
                },
                "handler": manage_admin,
                "category": "admin",
                "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
            },
            # === WEBHOOKS (2 tools) ===
            {
                "name": "glpi_search_webhook_integrations",  # 36 chars
                "description": (
                    "Webhooks, integracoes e callbacks HTTP no GLPI — listagem de endpoints configurados, estatisticas de "
                    "entrega e historico de notificacoes automaticas. Use scope para selecionar no GLPI: list (listar webhooks), "
                    "stats (metricas de entrega), deliveries (historico de tentativas). Retorna Markdown. Consulta somente leitura."
                ),  # 354 chars
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "scope": {"type": "string", "description": "Escopo da consulta de webhooks no GLPI. Valores: list (listar todos), stats (estatisticas de entrega), deliveries (historico de tentativas por webhook)", "enum": ["list", "stats", "deliveries"], "default": "list"},
                        "webhook_id": {"type": "string", "description": "ID numerico do webhook no GLPI, o mesmo que aparece na coluna ID da listagem (obrigatorio quando scope=deliveries). Aceita 4 ou '4'."},
                        "limit": {"type": "integer", "description": "Quantidade maxima de resultados (padrao: 10, maximo: 50)", "minimum": 1, "maximum": 50, "default": 10},
                        "offset": {"type": "integer", "description": "Deslocamento para paginacao (padrao: 0)", "minimum": 0, "default": 0},
                    },
                },
                "handler": search_webhooks,
                "category": "webhooks",
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
            },
            {
                "name": "glpi_manage_webhook_integrations",  # 36 chars
                "description": (
                    "Webhooks, integracoes e notificacoes automaticas no GLPI — cadastro, atualizacao, exclusao, teste de "
                    "conectividade, disparo manual e ativacao de endpoints que avisam sistemas externos quando algo muda. Use "
                    "action no GLPI: get, create, update, delete, test, trigger, enable, disable, retry. Acione para integrar o "
                    "GLPI a outra ferramenta, notificar um sistema a cada chamado novo ou diagnosticar entrega falhando. "
                    "Retorna Markdown."
                ),  # 330 chars
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "description": "Operacao sobre webhook no GLPI. Valores: get (detalhes), create (cadastrar), update (atualizar), delete (excluir), test (testar conectividade), trigger (disparo manual), enable (ativar), disable (desativar), retry (reenviar falhas)", "enum": ["get", "create", "update", "delete", "test", "trigger", "enable", "disable", "retry"]},
                        "webhook_id": {"type": "string", "description": "ID numerico do webhook no GLPI, o mesmo que aparece na coluna ID da listagem (obrigatorio para get, update, delete, test, enable, disable, retry). Aceita 4 ou '4'."},
                        "name": {"type": "string", "description": "Nome do webhook (obrigatorio para create)"},
                        "url": {"type": "string", "description": "URL de destino do callback HTTP (obrigatorio para create)"},
                        "event_type": {"type": "string", "description": "Tipo de evento que dispara o webhook (obrigatorio para create e trigger). Valores aceitos: ticket.created, ticket.updated, ticket.deleted, ticket.assigned, asset.created, asset.updated, asset.deleted, asset.reserved, user.created, user.updated, user.deleted, group.created, group.updated, group.deleted", "enum": ["ticket.created", "ticket.updated", "ticket.deleted", "ticket.assigned", "asset.created", "asset.updated", "asset.deleted", "asset.reserved", "user.created", "user.updated", "user.deleted", "group.created", "group.updated", "group.deleted"]},
                    },
                    "required": ["action"],
                },
                "handler": manage_webhooks,
                "category": "webhooks",
                "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
            },
            # === BRIDGE (4 tools) ===
            {
                "name": "glpi_list_available_resources",  # 32 chars
                "description": (
                    "Resources MCP, dados estaticos e referencias do GLPI — catalogo de URIs disponiveis para consulta direta "
                    "de entidades, status de tickets, categorias e prioridades no GLPI. Use quando precisar descobrir quais "
                    "dados de referencia estao acessiveis via protocolo MCP no GLPI. Retorna tabela Markdown."
                ),  # 327 chars
                "input_schema": {"type": "object"},
                "handler": bridge_tools.list_resources_tool,
                "category": "bridge",
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
            },
            {
                "name": "glpi_read_resource_by_uri",  # 28 chars - acceptable per Rule 3 exception
                "description": (
                    "Resource MCP e dados de referencia do GLPI — leitura do conteudo de uma URI especifica com entidades, "
                    "status ou categorias. Use quando ja souber a URI do resource no GLPI (ex: glpi://entities, "
                    "glpi://ticket-status, glpi://ticket-categories, glpi://priorities). Retorna conteudo Markdown formatado."
                ),  # 334 chars
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "uri": {"type": "string", "description": "URI do resource no GLPI. Valores aceitos: glpi://entities, glpi://ticket-status, glpi://ticket-categories, glpi://priorities", "enum": ["glpi://entities", "glpi://ticket-status", "glpi://ticket-categories", "glpi://priorities"]},
                    },
                    "required": ["uri"],
                },
                "handler": bridge_tools.read_resource_tool,
                "category": "bridge",
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
            },
            {
                "name": "glpi_list_available_prompts",  # 30 chars
                "description": (
                    "Prompts profissionais, relatorios e analises do GLPI — catalogo de 15 modelos prontos para gestores "
                    "e analistas de suporte tecnico com metricas de SLA, produtividade e tendencias. Use quando precisar "
                    "descobrir quais relatorios e analises estao disponiveis no GLPI. Retorna tabela Markdown."
                ),  # 325 chars
                "input_schema": {"type": "object"},
                "handler": bridge_tools.list_prompts_tool,
                "category": "bridge",
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
            },
            {
                "name": "glpi_get_prompt_template",  # 27 chars - acceptable per Rule 3
                "description": (
                    "Relatorios gerenciais, dashboards e analises pre-fabricadas do GLPI — EXECUTA um relatorio nomeado e "
                    "retorna os DADOS reais ja processados em Markdown (SLA, tendencias de chamados, produtividade de tecnicos, "
                    "ROI de ativos). NAO retorna template em branco — retorna o relatorio pronto. Para descobrir nomes disponiveis "
                    "chame glpi_list_available_prompts antes. Token ja fixa tenant — relatorio sai do escopo do cliente."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Nome do relatorio/prompt a executar no GLPI (ex: 'glpi_sla_performance', 'glpi_ticket_trends'; o prefixo glpi_ e opcional). Use glpi_list_available_prompts para ver os 15 disponiveis."},
                        "arguments": {"type": "object", "description": "Argumentos do relatorio no formato chave-valor (ex: {'periodo': '30d'}). Cada relatorio aceita argumentos especificos — consulte glpi_list_available_prompts para detalhes."},
                    },
                    "required": ["name"],
                },
                "handler": bridge_tools.get_prompt_tool,
                "category": "bridge",
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
            },
            # === KNOWLEDGE (1 tool) ===
            {
                "name": "glpi_search_knowledge_articles",  # 33 chars
                "description": (
                    "Base de conhecimento, solucoes e artigos tecnicos do GLPI — busca textual em resolucoes de chamados, "
                    "procedimentos e documentacao interna de suporte. Use quando precisar localizar solucoes ja documentadas "
                    "ou procedimentos operacionais registrados no GLPI. Retorna resultados em Markdown paginado."
                ),  # 338 chars
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Texto para busca na base de conhecimento do GLPI (minimo 2 caracteres)"},
                        "limit": {"type": "integer", "description": "Quantidade maxima de resultados (padrao: 10, maximo: 50)", "minimum": 1, "maximum": 50, "default": 10},
                    },
                    "required": ["query"],
                },
                "handler": bridge_tools.search_knowledge,
                "category": "knowledge",
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
            },
            {
                "name": "glpi_search_knowledge_unified",  # 29 chars
                "description": (
                    "Base de conhecimento unificada do GLPI — busca semantica (pgvector) e textual em chamados "
                    "resolvidos, artigos de ajuda e posts de comunidade, com ranking RRF que mistura as fontes e "
                    "rotula cada item. Use para duvidas, erros, mensagens de erro, sintomas ou how-to, achando "
                    "solucoes ja aplicadas no GLPI. Diferente de glpi_search_knowledge_articles (so artigos nativos "
                    "via REST). Retorna tabela Markdown."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Texto livre da duvida, erro ou sintoma para buscar na base de conhecimento do GLPI (minimo 2 caracteres)."},
                        "source": {"type": "string", "enum": ["all", "chamados", "help", "comunidade"], "default": "all", "description": "Fonte: all (todas com RRF), chamados (resolvidos do GLPI), help (artigos de ajuda), comunidade (forum)."},
                        "limit": {"type": "integer", "description": "Quantidade maxima de resultados (padrao 15, maximo 50).", "minimum": 1, "maximum": 50, "default": 15},
                        "tenant": {"type": "string", "description": "Opcional: restringe a busca a uma entidade/cliente (multi-tenant). Itens globais sempre aparecem."},
                    },
                    "required": ["query"],
                },
                "handler": kb_search_unified,
                "category": "knowledge",
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
            },
            # === ITIL ALEM DO INCIDENTE (2 tools) ===
            {
                "name": "glpi_search_itil_records",  # 24 chars
                "description": (
                    "Problemas, mudancas, projetos, contratos e fornecedores no GLPI — busca e listagem dos registros ITIL que "
                    "ficam ALEM do chamado comum, com filtro por situacao, prioridade, urgencia, categoria, entidade e periodo. "
                    "Use para 'problemas abertos', 'mudancas planejadas', 'RFC do mes', 'contratos vencendo', 'quais fornecedores "
                    "temos', 'causa raiz recorrente'. Para chamados/incidentes use glpi_search_helpdesk_tickets. Aceita "
                    "count_only para obter apenas o total do GLPI. Retorna tabela Markdown paginada. Somente leitura."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "record_type": {"type": "string", "description": "Tipo de registro ITIL no GLPI. Valores: problems (problemas/causa raiz), changes (mudancas/RFC), projects (projetos), contracts (contratos), suppliers (fornecedores).", "enum": ["problems", "changes", "projects", "contracts", "suppliers"]},
                        "query": {"type": "string", "description": "Texto para busca no titulo/nome do registro (minimo 2 caracteres)."},
                        "status": {"type": "string", "description": "Situacao do registro no GLPI. Para problemas e mudancas aceita o nome do status; para projetos e contratos, o estado; para fornecedores, ativo ou inativo."},
                        "priority": {"type": "integer", "description": "Prioridade de 1 (muito baixa) a 6 (maior). Nao se aplica a contratos e fornecedores.", "minimum": 1, "maximum": 6},
                        "urgency": {"type": "integer", "description": "Urgencia de 1 a 5. Aplica-se apenas a problemas e mudancas no GLPI.", "minimum": 1, "maximum": 5},
                        "category": {"type": "string", "description": "Categoria ITIL (problemas/mudancas) ou tipo (projeto, contrato, fornecedor). Aceita nome ou ID numerico."},
                        "entity_id": {"type": "integer", "description": "OPCIONAL — Token ja fixa tenant. So preencha para uma sub-entidade especifica."},
                        "entity_name": {"type": "string", "description": "OPCIONAL — Token ja fixa tenant. Nome de UMA sub-entidade, resolvido automaticamente."},
                        "date_from": {"type": "string", "description": "Inicio do periodo. Aceita AAAA-MM-DD, DD/MM/AAAA ou as palavras hoje e ontem."},
                        "date_to": {"type": "string", "description": "Fim do periodo. Aceita AAAA-MM-DD, DD/MM/AAAA ou as palavras hoje e ontem."},
                        "date_field": {"type": "string", "description": "Coluna de data usada no periodo. Padrao: data de abertura (problemas, mudancas, projetos), inicio de vigencia (contratos) e data de cadastro (fornecedores)."},
                        "sort_by": {"type": "string", "description": "Campo de ordenacao (nome do campo ou ID numerico no GLPI). Campo desconhecido cai no padrao do tipo."},
                        "order": {"type": "string", "description": "Direcao da ordenacao: asc (crescente) ou desc (decrescente, padrao).", "enum": ["asc", "desc"], "default": "desc"},
                        "limit": {"type": "integer", "description": "Quantidade maxima de resultados (padrao 10, maximo 50).", "minimum": 1, "maximum": 50, "default": 10},
                        "offset": {"type": "integer", "description": "Deslocamento para paginacao (padrao 0).", "minimum": 0, "default": 0},
                        "count_only": {"type": "boolean", "description": "Se true, retorna APENAS a quantidade total no GLPI, sem trazer os registros. Consulta barata para perguntas de volume.", "default": False},
                    },
                    "required": ["record_type"],
                },
                "handler": search_itil_records,
                "category": "itil",
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
            },
            {
                "name": "glpi_manage_itil_records",  # 24 chars
                "description": (
                    "Problemas, mudancas, projetos, contratos e fornecedores no GLPI — operacoes sobre UM registro ITIL: consulta "
                    "detalhada, cadastro, alteracao, exclusao, comentarios e vinculo com chamados. Use record_type + action no "
                    "GLPI: get, create, update, delete, add_followup, get_followups, link_ticket. Acione para abrir um problema a "
                    "partir de chamados repetidos, registrar uma mudanca, cadastrar contrato ou fornecedor. Para LISTAR use "
                    "glpi_search_itil_records. Exclusao e destrutiva e pode exigir confirmacao. Retorna Markdown."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "record_type": {"type": "string", "description": "Tipo de registro ITIL no GLPI. Valores: problems, changes, projects, contracts, suppliers.", "enum": ["problems", "changes", "projects", "contracts", "suppliers"]},
                        "action": {"type": "string", "description": "Operacao no GLPI. Valores: get (detalhe), create (cadastrar), update (alterar), delete (excluir), add_followup (comentar), get_followups (listar comentarios), link_ticket (vincular chamado ao problema ou mudanca).", "enum": ["get", "create", "update", "delete", "add_followup", "get_followups", "link_ticket"]},
                        "record_id": {"type": "integer", "description": "ID do registro no GLPI (obrigatorio para get, update, delete, add_followup, get_followups e link_ticket)."},
                        "name": {"type": "string", "description": "Titulo do problema/mudanca/projeto ou nome do contrato/fornecedor (obrigatorio em create)."},
                        "content": {"type": "string", "description": "Descricao detalhada do registro. Formatacao: o GLPI guarda este campo como HTML — use <br>, <p>, <strong>, <ul><li> para formatar. Markdown (**negrito**) NAO e interpretado e aparece literal. Aspas, & e acentos podem ser escritos normalmente."},
                        "comment": {"type": "string", "description": "Observacoes do registro (usado em projetos, contratos e fornecedores)."},
                        "status": {"type": "string", "description": "Situacao do registro no GLPI."},
                        "priority": {"type": "integer", "description": "Prioridade de 1 a 6.", "minimum": 1, "maximum": 6},
                        "urgency": {"type": "integer", "description": "Urgencia de 1 a 5 (problemas e mudancas).", "minimum": 1, "maximum": 5},
                        "impact": {"type": "integer", "description": "Impacto de 1 a 5 (problemas e mudancas).", "minimum": 1, "maximum": 5},
                        "category_id": {"type": "integer", "description": "ID da categoria ITIL ou do tipo (projeto, contrato, fornecedor) no GLPI."},
                        "state_id": {"type": "integer", "description": "ID do estado do projeto ou do contrato no GLPI."},
                        "entity_id": {"type": "integer", "description": "OPCIONAL — Token ja fixa tenant. So preencha para sub-entidade especifica."},
                        "entity_name": {"type": "string", "description": "OPCIONAL — Nome de sub-entidade, resolvido automaticamente."},
                        "begin_date": {"type": "string", "description": "Inicio de vigencia do contrato ou inicio planejado do projeto (AAAA-MM-DD)."},
                        "end_date": {"type": "string", "description": "Fim planejado do projeto (AAAA-MM-DD). Em contratos, o GLPI calcula o fim a partir do inicio mais a duracao."},
                        "duration": {"type": "integer", "description": "Duracao do contrato em meses."},
                        "periodicity": {"type": "integer", "description": "Periodicidade do contrato em meses."},
                        "num": {"type": "string", "description": "Numero do contrato no GLPI."},
                        "manager_id": {"type": "integer", "description": "ID do responsavel pelo projeto."},
                        "percent_done": {"type": "integer", "description": "Percentual concluido do projeto (0 a 100).", "minimum": 0, "maximum": 100},
                        "code": {"type": "string", "description": "Codigo do projeto."},
                        "is_active": {"type": "boolean", "description": "Situacao ativa do fornecedor."},
                        "email": {"type": "string", "description": "E-mail do fornecedor."},
                        "phone": {"type": "string", "description": "Telefone do fornecedor."},
                        "website": {"type": "string", "description": "Site do fornecedor."},
                        "followup_content": {"type": "string", "description": "Texto do comentario (obrigatorio em add_followup)."},
                        "is_private": {"type": "boolean", "description": "Se true, o comentario fica visivel apenas para tecnicos.", "default": False},
                        "ticket_id": {"type": "integer", "description": "ID do chamado a vincular (obrigatorio em link_ticket, apenas para problemas e mudancas)."},
                        "purge": {"type": "boolean", "description": "Se true, exclui definitivamente; se false (padrao), envia para a lixeira do GLPI.", "default": False},
                        "confirmation_token": {"type": "string", "description": "Token de confirmacao exigido na exclusao quando o safety guard esta ativo."},
                        "reason": {"type": "string", "description": "Motivo da exclusao (minimo 10 caracteres) quando o safety guard esta ativo."},
                        "fields": {"type": "object", "description": "Campos adicionais do GLPI em formato chave-valor, para colunas nao cobertas pelos parametros acima."},
                    },
                    "required": ["record_type", "action"],
                },
                "handler": manage_itil_records,
                "category": "itil",
                "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
            },
            # === BUSCA AVANCADA (1 tool) ===
            {
                "name": "glpi_search_records_by_criteria",  # 31 chars
                "description": (
                    "Registros de qualquer tipo no GLPI por criterios livres — monta filtros combinados com E/OU sobre "
                    "chamados, ativos, usuarios, contratos ou qualquer itemtype, sem depender dos filtros prontos das outras "
                    "tools. Use quando a pergunta nao couber nas buscas especificas do GLPI, para contar registros sem lista-los "
                    "(scope=count) ou para descobrir quais campos existem (scope=fields). Campos podem ser informados por NOME. "
                    "Ferramenta de apoio: prefira as tools especificas quando elas atenderem. Retorna Markdown."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "itemtype": {"type": "string", "description": "Tipo de registro no GLPI. Exemplos: Ticket (chamado), Computer (computador), User (usuario), Problem, Change, Contract, Supplier, Software, Monitor, Printer, KnowbaseItem."},
                        "scope": {"type": "string", "description": "O que fazer no GLPI. Valores: search (traz os registros, padrao), count (traz apenas o total, consulta barata), fields (lista os campos disponiveis para filtrar e ordenar).", "enum": ["search", "count", "fields"], "default": "search"},
                        "criteria": {"type": "array", "description": "Lista de condicoes. Cada item: field (nome do campo ou ID), searchtype (contains, equals, notequals, lessthan, morethan, under, empty), value e link (AND ou OR, aplicado a partir da segunda condicao). ATENCAO: 'morethan' e 'lessthan' so funcionam como comparacao em campos de DATA. Em campo numerico ou de enum eles colapsam para igualdade — varredura completa de 0 a 7 sobre a prioridade de chamados, que tem 6 valores reais distintos, deu morethan(N) = lessthan(N) = equals(N) em todos os pontos. Uma faixa numerica devolveria uma fatia exata parecendo um intervalo, sem erro. Estes dois operadores sao RECUSADOS fora de colunas de data; para conjuntos use varios criterios com link OR.", "items": {"type": "object"}},
                        "fields": {"type": "array", "description": "Colunas a retornar, por nome ou ID. Campo desconhecido e ignorado com aviso.", "items": {"type": "string"}},
                        "sort_by": {"type": "string", "description": "Campo de ordenacao, por nome ou ID numerico do GLPI."},
                        "order": {"type": "string", "description": "Direcao da ordenacao: asc ou desc.", "enum": ["asc", "desc"]},
                        "limit": {"type": "integer", "description": "Quantidade maxima de registros (padrao 10, maximo 50).", "minimum": 1, "maximum": 50, "default": 10},
                        "offset": {"type": "integer", "description": "Deslocamento para paginacao (padrao 0).", "minimum": 0, "default": 0},
                        "field_filter": {"type": "string", "description": "Usado com scope=fields: filtra os campos listados por um trecho do nome (ex: data, status)."},
                    },
                    "required": ["itemtype"],
                },
                "handler": search_records,
                "category": "search",
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
            },
        ]

        # @MX:WARN: glpi_manage_ticket_ai_analysis stays out of tools/list while
        # settings.enable_ai_analysis is False.
        # @MX:REASON: AIIntegrationService is an in-memory job store that never
        # calls GLPI, and configure_agents() has no caller, so _agents_configured
        # is permanently False. In that state action=trigger answers "disparada
        # com sucesso" for ANY ticket_id (even one that does not exist) and
        # action=publish answers "realizada com sucesso" without writing a single
        # byte to the ticket — a model reading that reports a published AI
        # analysis to the user that does not exist anywhere. The handler and the
        # service are kept intact so wiring a real agent is a one-flag change.
        gated = {"glpi_manage_ticket_ai_analysis"} if not settings.enable_ai_analysis else set()

        for tool_def in CONSOLIDATED_TOOLS:
            if tool_def["name"] in gated:
                continue
            tools[tool_def["name"]] = tool_def

        if gated:
            logger.info(
                f"AI analysis tool not registered (ENABLE_AI_ANALYSIS=false): {sorted(gated)}"
            )

        logger.info(
            f"Registered {len(tools)} consolidated MCP tools (SPEC-GLPI-ENHANCE-001/F04)"
        )
        return tools

    def _get_tool_description(self, tool_name: str) -> str:
        """
        Obtém descrição da tool conforme SPEC.md seção 4.2.

        Args:
            tool_name: Nome da tool

        Returns:
            Descrição da tool
        """
        descriptions = {
            # ============= TICKETS (18 tools) =============
            "glpi_list_tickets": "Chamados, tickets e incidentes no GLPI — listagem com filtros por status, entidade e paginação. Use quando precisar consultar solicitações abertas, pendentes ou fechadas de um cliente no GLPI. Retorna lista com id, título, status, prioridade e data de abertura. Consulta somente leitura.",
            "glpi_get_ticket": "Chamado e seus detalhes completos no GLPI — consulta por ID com todos os campos do ticket. Use quando já possuir o ID do chamado e precisar de informações detalhadas no GLPI. Retorna id, título, descrição, status, prioridade, urgência, datas, solicitante, entidade e SLA.",
            "glpi_get_ticket_by_id": "Chamado por ID numérico no GLPI — obtém detalhes completos de um ticket, incidente ou requisição específica. Use quando tiver o ID do chamado e precisar de todos os campos no GLPI. Retorna os mesmos dados de glpi_get_ticket. Consulta somente leitura.",
            "glpi_get_ticket_by_number": "Chamado por número (string) no GLPI — busca ticket pelo campo número, que pode diferir do ID interno. Use quando o usuário mencionar 'chamado #X' ou 'ticket número X' no GLPI. Retorna detalhes completos do incidente ou requisição. Em alguns ambientes GLPI, número e ID são distintos.",
            "glpi_create_ticket": "Chamado, incidente ou requisição no GLPI — criação de novo ticket com título, descrição e prioridade. Use quando precisar abrir uma nova solicitação ou demanda de suporte no GLPI. Retorna ID do chamado criado. Aceita entity_name para vincular ao cliente correto.",
            "glpi_update_ticket": "Chamado e suas propriedades no GLPI — atualização de status, prioridade ou técnico atribuído em ticket existente. Use quando precisar modificar dados de um incidente ou requisição no GLPI. Retorna o chamado atualizado. Não altera histórico de acompanhamentos.",
            "glpi_delete_ticket": "Chamado e remoção permanente no GLPI — exclusão definitiva de um ticket, incidente ou requisição do sistema. Use apenas quando for necessário remover completamente um chamado do GLPI. OPERAÇÃO DESTRUTIVA e irreversível. Requer parâmetro ticket_id obrigatório.",
            "glpi_assign_ticket": "Chamado e atribuição de técnico no GLPI — vincula um ticket a um usuário responsável pelo atendimento. Use quando precisar distribuir ou reatribuir incidentes e requisições a técnicos no GLPI. Requer ticket_id e user_id do técnico. Não altera status do chamado.",
            "glpi_close_ticket": "Chamado e encerramento com resolução no GLPI — fecha um ticket registrando a solução aplicada. Use quando o incidente ou requisição estiver resolvido e precisar registrar a resolução final no GLPI. Muda status para fechado (5). Diferente de glpi_resolve_ticket que marca solucionado (4).",
            "glpi_find_similar_tickets": "Chamados similares no GLPI — busca tickets com problemas parecidos usando algoritmo de similaridade textual. Use quando precisar encontrar incidentes ou requisições semelhantes para reutilizar soluções no GLPI. Aceita threshold (0-1) para ajustar sensibilidade. Retorna lista ranqueada por score.",
            "glpi_search_similar_tickets": "Chamados similares no GLPI — versão simplificada da busca por similaridade textual de tickets e incidentes. Use quando precisar localizar solicitações parecidas sem configurar threshold no GLPI. Diferente de glpi_find_similar_tickets que aceita threshold customizado. Retorna lista de tickets semelhantes.",
            "glpi_search_tickets": "Chamados e busca textual no GLPI — pesquisa tickets por palavras-chave em título e conteúdo. Use quando precisar localizar incidentes, requisições ou solicitações por termos específicos no GLPI. Aceita filtro por entidade. Retorna lista paginada. Mínimo 2 caracteres na query.",
            "glpi_get_ticket_stats": "Estatísticas de chamados no GLPI — métricas agregadas por status, prioridade e entidade. Use quando precisar de relatórios, dashboards ou análise quantitativa de tickets e incidentes no GLPI. Retorna totais por status (abertos, pendentes, resolvidos, fechados) e por prioridade. Consulta somente leitura.",
            "glpi_get_ticket_history": "Histórico de alterações de chamado no GLPI — rastreamento completo de mudanças em um ticket. Use quando precisar auditar quem alterou o quê e quando em um incidente ou requisição no GLPI. Retorna mudanças de status, atribuições, atualizações de campos com autor e timestamp.",
            "glpi_add_ticket_followup": "Acompanhamento de chamado no GLPI — adiciona comentário ou interação a um ticket existente. Use quando precisar registrar comunicações, atualizações ou notas em incidentes e requisições no GLPI. Aceita is_private para notas visíveis apenas a técnicos. Requer ticket_id e content.",
            "glpi_post_private_note": "Nota privada em chamado no GLPI — adiciona anotação interna visível apenas para técnicos e equipe de suporte. Use quando precisar registrar observações internas que o solicitante não deve ver em tickets do GLPI. Diferente de glpi_add_ticket_followup com is_private. Requer ticket_id e content.",
            "glpi_get_ticket_followups": "Acompanhamentos de chamado no GLPI — lista todos os comentários e interações de um ticket específico. Use quando precisar consultar o histórico de comunicações de um incidente ou requisição no GLPI. Retorna lista com id, conteúdo, data, autor e flag de privacidade. Consulta somente leitura.",
            "glpi_resolve_ticket": "Resolução de chamado no GLPI — registra a solução técnica de um ticket, marcando como solucionado (status 4). Use quando o incidente tiver solução definida mas ainda aguardar validação do solicitante no GLPI. Diferente de glpi_close_ticket que fecha diretamente (status 5). Requer ticket_id e solution.",
            # ============= ASSETS (20 tools) =============
            "glpi_list_assets": "Ativos de TI, equipamentos e patrimônio no GLPI — listagem com filtros por tipo, entidade e paginação. Use quando precisar consultar o inventário de computadores, monitores, impressoras ou periféricos no GLPI. Retorna lista com id, nome, serial, status e localização. Consulta somente leitura.",
            "glpi_get_asset": "Ativo e detalhes completos no GLPI — consulta equipamento específico por tipo e ID. Use quando já possuir o ID e tipo do patrimônio e precisar de informações detalhadas no GLPI. Retorna id, nome, serial, status, localização, fabricante, modelo e usuário responsável pelo equipamento.",
            "glpi_create_asset": "Ativo, equipamento ou patrimônio no GLPI — cadastro de novo item no inventário de TI. Use quando precisar registrar um computador, monitor, impressora ou periférico no GLPI. Requer asset_type e nome obrigatórios. Aceita serial, entidade e localização. Retorna ID do ativo criado.",
            "glpi_update_asset": "Ativo e atualização de propriedades no GLPI — modifica dados de equipamento ou patrimônio existente no inventário. Use quando precisar alterar nome, serial, status ou localização de um item de TI no GLPI. Requer asset_type e asset_id. Retorna o ativo atualizado com os campos modificados.",
            "glpi_delete_asset": "Ativo e remoção permanente no GLPI — exclusão definitiva de equipamento ou patrimônio do inventário de TI. Use apenas quando for necessário remover completamente um item do GLPI. OPERAÇÃO DESTRUTIVA e irreversível. Requer asset_type e asset_id obrigatórios.",
            "glpi_search_assets": "Ativos e busca inteligente no GLPI — Smart Search v2.0 com pesquisa em nome, serial, contact e usuário vinculado. Use quando precisar localizar equipamentos ou patrimônio por texto livre no GLPI. FALLBACK: se o usuário foi deletado (sync LDAP), busca automaticamente em deletados.",
            "glpi_get_asset_reservations": "Reservas de ativo no GLPI — consulta agendamentos de um equipamento específico por tipo e ID. Use quando precisar verificar disponibilidade ou ocupação de um patrimônio reservável no GLPI. Retorna lista de reservas com datas, usuário e comentário. Consulta somente leitura.",
            "glpi_create_reservation": "Reserva de ativo no GLPI — agendamento de uso de equipamento com data início e fim em formato ISO 8601. Use quando precisar reservar computador, monitor ou periférico para um período específico no GLPI. Valida conflitos automaticamente. Requer asset_type, asset_id, start_date e end_date.",
            "glpi_list_reservations": "Reservas de ativos no GLPI — listagem de todos os agendamentos de equipamentos e patrimônio com filtros. Use quando precisar consultar reservas ativas de dispositivos no GLPI. Retorna id, ativo, usuário, período e status de cada reserva. Aceita filtro por entidade. Consulta somente leitura.",
            "glpi_list_reservable_items": "Itens reserváveis no GLPI — lista ativos habilitados para reserva no sistema de patrimônio. Use quando precisar saber quais equipamentos e dispositivos estão configurados como reserváveis no GLPI. Nem todo ativo é reservável — precisa ser habilitado pelo administrador. Aceita filtro por entidade.",
            "glpi_update_reservation": "Reserva e atualização de agendamento no GLPI — modifica datas ou comentário de uma reserva de equipamento existente. Use quando precisar alterar período ou detalhes de uso de um ativo no GLPI. Requer reservation_id obrigatório. Aceita start_date e end_date em formato ISO 8601.",
            "glpi_get_asset_stats": "Estatísticas de ativos no GLPI — métricas agregadas por tipo de equipamento, status, localização e fabricante. Use quando precisar de relatórios quantitativos do inventário de patrimônio e dispositivos no GLPI. Aceita filtro por entidade. Retorna totais categorizados. Consulta somente leitura.",
            "glpi_list_computers": "Computadores e dados enriquecidos no GLPI — listagem com memória, CPU, AnyDesk, contact e informações do usuário em uma única chamada. Use quando precisar consultar máquinas com detalhes de hardware no GLPI. NÃO use glpi_get_computer_details para listar — esta tool já traz dados completos.",
            "glpi_get_computer_details": "Computador e detalhes granulares no GLPI — componentes individuais de memória, CPU, discos, rede, sistema operacional e software instalado. Use quando precisar de informações detalhadas de UMA máquina específica no GLPI. Para listar múltiplos computadores, use glpi_list_computers.",
            "glpi_list_monitors": "Monitores, telas e displays no GLPI — listagem do inventário de vídeo com filtros por entidade. Use quando precisar consultar monitores cadastrados no patrimônio de TI do GLPI. Retorna id, nome, serial, fabricante, modelo e tamanho em polegadas. Consulta somente leitura.",
            "glpi_get_monitor": "Monitor e detalhes completos no GLPI — consulta display específico por ID com todos os campos do patrimônio. Use quando precisar de informações detalhadas de um monitor ou tela do inventário no GLPI. Retorna id, nome, serial, fabricante, modelo, tamanho, comentário, entidade e localização.",
            "glpi_list_software": "Softwares e licenças no GLPI — listagem de programas cadastrados no inventário com contagem de instalações. Use quando precisar consultar aplicativos, programas ou sistemas do parque de TI no GLPI. Retorna id, nome, publisher, validade da licença e total de instalações. Consulta somente leitura.",
            "glpi_get_software": "Software e detalhes completos no GLPI — consulta programa específico por ID com versões e instalações ativas. Use quando precisar de informações detalhadas de um aplicativo ou sistema cadastrado no inventário do GLPI. Retorna id, nome, publisher, versões, instalações e licenças vinculadas.",
            "glpi_list_devices": "Dispositivos de rede, telefones e periféricos no GLPI — listagem por tipo de equipamento do inventário. Use quando precisar consultar switches, roteadores, telefones ou periféricos cadastrados no GLPI. Aceita device_type para filtrar. Retorna lista com id, nome, serial e entidade.",
            "glpi_get_device": "Dispositivo e detalhes específicos no GLPI — consulta equipamento de rede, telefone ou periférico por tipo e ID. Use quando precisar de informações completas de um switch, roteador ou periférico no inventário do GLPI. Requer device_type e device_id obrigatórios. Retorna dados específicos.",
            # ============= ADMIN/USERS (13 tools) =============
            "glpi_list_users": "Usuários, colaboradores e técnicos no GLPI — listagem com filtros por entidade, grupo, perfil e status. Use quando precisar consultar pessoas cadastradas, membros de equipe ou funcionários no GLPI. Retorna id, login, nome, sobrenome, email e status ativo. Consulta somente leitura.",
            "glpi_search_users": "Usuários e busca completa no GLPI — pesquisa por nome, sobrenome, email ou username com todos os 20+ campos. Use quando precisar localizar colaboradores, técnicos ou funcionários por qualquer critério no GLPI. FALLBACK: se nenhum ativo encontrado, busca automaticamente em deletados (sync AD/LDAP).",
            "glpi_get_user": "Usuário e detalhes completos no GLPI — consulta colaborador específico por ID com todos os campos disponíveis. Use quando já possuir o ID do técnico ou funcionário e precisar de informações detalhadas no GLPI. Retorna dados pessoais, contatos, localização, cargo, perfil e status.",
            "glpi_create_user": "Usuário, colaborador ou técnico no GLPI — cadastro de nova pessoa no sistema com dados completos. Use quando precisar criar um novo membro, funcionário ou conta de acesso no GLPI. Requer name (login) obrigatório. Aceita dados pessoais, contato, perfil, grupo e tipo de autenticação (Local, LDAP, Mail).",
            "glpi_update_user": "Usuário e atualização de dados no GLPI — modifica informações de colaborador ou técnico existente no cadastro. Use quando precisar alterar nome, email, telefone, cargo ou status de uma pessoa no GLPI. Requer user_id obrigatório. Retorna usuário atualizado com campos modificados.",
            "glpi_delete_user": "Usuário e remoção no GLPI — exclusão ou desativação de colaborador, técnico ou conta do sistema. Use quando precisar remover acesso de um funcionário ou membro no GLPI. Pode ser desativação lógica ou exclusão física conforme configuração do ambiente. OPERAÇÃO DESTRUTIVA. Requer user_id.",
            "glpi_list_groups": "Grupos, equipes e times no GLPI — listagem de agrupamentos de usuários com filtros por entidade. Use quando precisar consultar departamentos, setores ou equipes técnicas cadastradas no GLPI. Retorna id, nome, descrição, entidade e quantidade de membros. Consulta somente leitura.",
            "glpi_get_group": "Grupo e detalhes completos no GLPI — consulta equipe específica por ID com lista de membros e configurações. Use quando precisar de informações detalhadas de um departamento, setor ou time técnico no GLPI. Retorna id, nome, descrição, entidade e lista de usuários membros.",
            "glpi_create_group": "Grupo, equipe ou departamento no GLPI — criação de novo agrupamento de usuários para organização do suporte. Use quando precisar criar um time, setor ou departamento para organizar colaboradores e técnicos no GLPI. Requer nome obrigatório. Aceita descrição e entidade.",
            "glpi_list_entities": "Entidades, clientes e organizações no GLPI — listagem de empresas cadastradas com hierarquia e filtros. Use quando precisar consultar clientes, filiais ou unidades de negócio no GLPI. Retorna id, nome, caminho completo, entidade pai, endereço e telefone. Aceita filtro por parent_id.",
            "glpi_get_entity": "Entidade e detalhes completos no GLPI — consulta cliente ou organização específica por ID com configurações. Use quando precisar de informações detalhadas de uma empresa, filial ou unidade cadastrada no GLPI. Retorna id, nome, caminho, entidade pai, endereço, contatos e configurações de SLA.",
            "glpi_list_locations": "Localizações, escritórios e filiais no GLPI — listagem de endereços e sites cadastrados no patrimônio. Use quando precisar consultar salas, prédios ou filiais vinculadas ao inventário de TI no GLPI. Retorna id, nome, caminho completo, entidade, endereço, prédio e sala. Consulta somente leitura.",
            "glpi_get_location": "Localização e detalhes completos no GLPI — consulta endereço ou site específico por ID com coordenadas. Use quando precisar de informações detalhadas de um escritório, prédio ou filial cadastrada no GLPI. Retorna id, nome, caminho, entidade, endereço, latitude, longitude, prédio e sala.",
            # ============= WEBHOOKS (12 tools) =============
            "glpi_list_webhooks": "Webhooks e integrações no GLPI — listagem de endpoints configurados para notificações automáticas de eventos. Use quando precisar consultar integrações ativas ou inativas de callbacks HTTP no GLPI. Retorna id, nome, URL de destino, tipo de evento e status. Aceita filtro por is_active.",
            "glpi_get_webhook": "Webhook e detalhes completos no GLPI — consulta integração específica por ID com estatísticas de entrega. Use quando precisar de informações detalhadas de um endpoint de callback configurado no GLPI. Retorna id, nome, URL, tipo de evento, secret, headers e delivery_stats.",
            "glpi_create_webhook": "Webhook e nova integração no GLPI — cadastro de endpoint para receber notificações automáticas de eventos. Use quando precisar configurar um callback HTTP para tickets, ativos ou outros eventos no GLPI. Requer nome, URL de destino e tipo de evento. Aceita secret para assinatura HMAC.",
            "glpi_update_webhook": "Webhook e atualização de integração no GLPI — modifica configuração de endpoint de notificação existente. Use quando precisar alterar URL, nome ou status de ativação de um callback HTTP no GLPI. Requer webhook_id obrigatório. Aceita name, url e is_active para ativação ou desativação.",
            "glpi_delete_webhook": "Webhook e remoção permanente no GLPI — exclusão definitiva de integração de notificação automática do sistema. Use apenas quando for necessário remover completamente um endpoint de callback do GLPI. OPERAÇÃO DESTRUTIVA e irreversível. Requer webhook_id obrigatório.",
            "glpi_test_webhook": "Webhook e teste de conectividade no GLPI — envia payload de verificação para confirmar funcionamento do endpoint. Use quando precisar validar se uma integração de callback está respondendo corretamente no GLPI. Requer webhook_id. Retorna status HTTP da entrega de teste.",
            "glpi_get_webhook_deliveries": "Entregas de webhook no GLPI — histórico de tentativas de notificação de um endpoint específico configurado. Use quando precisar diagnosticar falhas ou verificar entregas de integrações no GLPI. Retorna tentativas, status HTTP, response_code e detalhes de erro. Consulta somente leitura.",
            "glpi_trigger_webhook": "Webhook e disparo manual no GLPI — envia evento customizado para endpoints de integração configurados. Use quando precisar testar integrações ou disparar notificações manualmente no GLPI. Requer event_type obrigatório. Aceita payload com dados customizados para o evento disparado.",
            "glpi_get_webhook_stats": "Estatísticas de webhooks no GLPI — métricas agregadas de integrações e entregas de notificações automáticas. Use quando precisar de relatórios sobre callbacks HTTP configurados no GLPI. Retorna total configurados, ativos, entregas com sucesso e falha, e latência média. Consulta somente leitura.",
            "glpi_enable_webhook": "Webhook e ativação no GLPI — reativa um endpoint de notificação automática previamente desativado. Use quando precisar religar uma integração de callback que estava pausada no GLPI. Requer webhook_id obrigatório. O webhook volta a receber eventos conforme configuração original.",
            "glpi_disable_webhook": "Webhook e desativação temporária no GLPI — pausa um endpoint de notificação automática sem excluí-lo do sistema. Use quando precisar suspender temporariamente uma integração de callback no GLPI. Requer webhook_id. Para remoção definitiva, use glpi_delete_webhook.",
            "glpi_retry_failed_deliveries": "Entregas falhadas de webhook no GLPI — re-tentativa de notificações que não foram entregues ao endpoint de destino. Use quando o servidor estava indisponível e as entregas falharam no GLPI. Requer webhook_id obrigatório. Reprocessa todas as entregas com status de falha.",
            # ============= AI TOOLS (3 tools) =============
            "glpi_trigger_ai_analysis": "Análise de IA em chamados no GLPI — dispara processamento inteligente de tickets pendentes com sugestões automáticas. Use quando precisar de categorização, priorização e sugestões de solução baseadas no histórico do GLPI. Analisa conteúdo dos incidentes e requisições pendentes.",
            "glpi_get_ai_analysis_result": "Resultado de análise de IA no GLPI — obtém sugestões geradas pelo último processamento inteligente de chamados. Use quando precisar consultar recomendações de categorização, priorização e soluções de tickets no GLPI. Retorna tickets analisados, categorias sugeridas e soluções similares.",
            "glpi_publish_ai_response": "Resposta de IA em chamado no GLPI — publica sugestão gerada por inteligência artificial como acompanhamento em um ticket. Use quando precisar adicionar resposta automatizada com marcação de origem IA em incidentes do GLPI. A resposta é adicionada como followup identificado.",
            # ============= PROMPTS (2 tools) =============
            "glpi_list_prompts": "Prompts profissionais no GLPI — catálogo de 15 modelos prontos para gestores e analistas de suporte técnico. Use quando precisar descobrir quais relatórios e análises estão disponíveis no sistema GLPI. Retorna nome, descrição, categoria (gestão/suporte), público-alvo e argumentos de cada prompt.",
            "glpi_get_prompt": "Prompt e execução de modelo no GLPI — processa um relatório ou análise específica com argumentos customizados. Use quando precisar gerar relatório de SLA, tendências, produtividade ou investigação no GLPI. Retorna resultado em formato compact (10 linhas) e detailed (Markdown completo).",
        }

        return descriptions.get(tool_name, f"Tool MCP: {tool_name}")

    def _get_tool_schema(self, tool_name: str, category: str) -> Dict[str, Any]:
        """
        Obtém schema JSON específico para cada tool.
        Schemas precisos evitam que a IA envie parâmetros errados.

        Args:
            tool_name: Nome da tool
            category: Categoria da tool

        Returns:
            Schema JSON específico da tool
        """
        # ============= SCHEMAS ESPECÍFICOS POR TOOL =============
        specific_schemas = {
            # ----- TICKETS -----
            "glpi_list_tickets": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "description": "Status do chamado no GLPI. Valores: new (novo), assigned (atribuido), planned (planejado), pending (pendente), solved (solucionado), closed (fechado)",
                        "enum": ["new", "assigned", "planned", "pending", "solved", "closed"],
                    },
                    "entity_id": {
                        "type": "integer",
                        "description": "ID da entidade/cliente",
                    },
                    "entity_name": {
                        "type": "string",
                        "description": "Nome da entidade/cliente (ex: 'Acme', 'Example Client')",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "default": 10,
                    },
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                },
            },
            "glpi_get_ticket": {
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "integer", "description": "ID do ticket"}
                },
                "required": ["ticket_id"],
            },
            "glpi_get_ticket_by_id": {
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "integer", "description": "ID do ticket"}
                },
                "required": ["ticket_id"],
            },
            "glpi_get_ticket_by_number": {
                "type": "object",
                "properties": {
                    "ticket_number": {
                        "type": "string",
                        "description": "Número do ticket",
                    }
                },
                "required": ["ticket_number"],
            },
            "glpi_create_ticket": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Título do ticket"},
                    "description": {
                        "type": "string",
                        "description": "Descrição detalhada do problema",
                    },
                    "priority": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 5,
                        "default": 3,
                    },
                    "entity_id": {
                        "type": "integer",
                        "description": "ID da entidade/cliente",
                    },
                    "entity_name": {
                        "type": "string",
                        "description": "Nome da entidade/cliente",
                    },
                    "category_id": {
                        "type": "integer",
                        "description": "ID da categoria",
                    },
                    "requester_id": {
                        "type": "integer",
                        "description": "ID do solicitante",
                    },
                },
                "required": ["title", "description"],
            },
            "glpi_update_ticket": {
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "integer", "description": "ID do ticket"},
                    "status": {
                        "type": "string",
                        "description": "Novo status do chamado no GLPI. Valores: new (novo), assigned (atribuido), planned (planejado), pending (pendente), solved (solucionado), closed (fechado)",
                        "enum": ["new", "assigned", "planned", "pending", "solved", "closed"],
                    },
                    "priority": {"type": "integer", "minimum": 1, "maximum": 5},
                    "assignee_id": {
                        "type": "integer",
                        "description": "ID do técnico atribuído",
                    },
                },
                "required": ["ticket_id"],
            },
            "glpi_delete_ticket": {
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "integer", "description": "ID do ticket"}
                },
                "required": ["ticket_id"],
            },
            "glpi_assign_ticket": {
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "integer", "description": "ID do ticket"},
                    "user_id": {
                        "type": "integer",
                        "description": "ID do usuário/técnico para atribuir",
                    },
                },
                "required": ["ticket_id", "user_id"],
            },
            "glpi_close_ticket": {
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "integer", "description": "ID do ticket"},
                    "resolution": {
                        "type": "string",
                        "description": "Texto da solução/resolução",
                    },
                },
                "required": ["ticket_id", "resolution"],
            },
            "glpi_search_tickets": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Texto para buscar nos tickets (mínimo 2 caracteres)",
                    },
                    "entity_id": {
                        "type": "integer",
                        "description": "ID da entidade/cliente",
                    },
                    "entity_name": {
                        "type": "string",
                        "description": "Nome da entidade/cliente",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "default": 10,
                    },
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                },
                "required": ["query"],
            },
            "glpi_find_similar_tickets": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Título para buscar similares",
                    },
                    "description": {
                        "type": "string",
                        "description": "Descrição para buscar similares",
                    },
                    "threshold": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 1,
                        "default": 0.6,
                    },
                },
                "required": ["title"],
            },
            "glpi_search_similar_tickets": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Título para buscar similares",
                    },
                    "description": {
                        "type": "string",
                        "description": "Descrição para buscar similares",
                    },
                },
                "required": ["title"],
            },
            "glpi_get_ticket_stats": {
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "integer",
                        "description": "ID da entidade/cliente",
                    },
                    "entity_name": {
                        "type": "string",
                        "description": "Nome da entidade/cliente",
                    },
                },
            },
            "glpi_get_ticket_history": {
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "integer", "description": "ID do ticket"}
                },
                "required": ["ticket_id"],
            },
            "glpi_add_ticket_followup": {
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "integer", "description": "ID do ticket"},
                    "content": {
                        "type": "string",
                        "description": "Conteúdo do acompanhamento",
                    },
                    "is_private": {"type": "boolean", "default": False},
                },
                "required": ["ticket_id", "content"],
            },
            "glpi_post_private_note": {
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "integer", "description": "ID do ticket"},
                    "content": {
                        "type": "string",
                        "description": "Conteúdo da nota privada",
                    },
                },
                "required": ["ticket_id", "content"],
            },
            "glpi_get_ticket_followups": {
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "integer", "description": "ID do ticket"}
                },
                "required": ["ticket_id"],
            },
            "glpi_resolve_ticket": {
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "integer", "description": "ID do ticket"},
                    "solution": {"type": "string", "description": "Texto da solução"},
                },
                "required": ["ticket_id", "solution"],
            },
            # ----- ASSETS -----
            "glpi_list_assets": {
                "type": "object",
                "properties": {
                    "asset_type": {
                        "type": "string",
                        "description": "Tipo de ativo no GLPI. Valores: Computer, Monitor, Printer, NetworkEquipment, Phone, Peripheral",
                        "enum": [
                            "Computer",
                            "Monitor",
                            "Printer",
                            "NetworkEquipment",
                            "Phone",
                            "Peripheral",
                        ],
                    },
                    "entity_id": {
                        "type": "integer",
                        "description": "ID da entidade/cliente",
                    },
                    "entity_name": {
                        "type": "string",
                        "description": "Nome da entidade/cliente",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "default": 10,
                    },
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                },
            },
            "glpi_get_asset": {
                "type": "object",
                "properties": {
                    "asset_type": {
                        "type": "string",
                        "description": "Tipo de ativo no GLPI. Valores: Computer, Monitor, Printer, NetworkEquipment, Phone, Peripheral",
                        "enum": [
                            "Computer",
                            "Monitor",
                            "Printer",
                            "NetworkEquipment",
                            "Phone",
                            "Peripheral",
                        ],
                    },
                    "asset_id": {"type": "integer", "description": "ID do asset"},
                },
                "required": ["asset_type", "asset_id"],
            },
            "glpi_create_asset": {
                "type": "object",
                "properties": {
                    "asset_type": {
                        "type": "string",
                        "description": "Tipo de ativo no GLPI. Valores: Computer, Monitor, Printer, NetworkEquipment, Phone, Peripheral",
                        "enum": [
                            "Computer",
                            "Monitor",
                            "Printer",
                            "NetworkEquipment",
                            "Phone",
                            "Peripheral",
                        ],
                    },
                    "name": {"type": "string", "description": "Nome do asset"},
                    "serial_number": {
                        "type": "string",
                        "description": "Número de série",
                    },
                    "entity_id": {"type": "integer", "description": "ID da entidade"},
                    "entity_name": {
                        "type": "string",
                        "description": "Nome da entidade",
                    },
                },
                "required": ["asset_type", "name"],
            },
            "glpi_update_asset": {
                "type": "object",
                "properties": {
                    "asset_type": {
                        "type": "string",
                        "description": "Tipo de ativo no GLPI. Valores: Computer, Monitor, Printer, NetworkEquipment, Phone, Peripheral",
                        "enum": [
                            "Computer",
                            "Monitor",
                            "Printer",
                            "NetworkEquipment",
                            "Phone",
                            "Peripheral",
                        ],
                    },
                    "asset_id": {"type": "integer", "description": "ID do asset"},
                    "name": {"type": "string"},
                    "serial_number": {"type": "string"},
                    "status": {"type": "string"},
                },
                "required": ["asset_type", "asset_id"],
            },
            "glpi_delete_asset": {
                "type": "object",
                "properties": {
                    "asset_type": {
                        "type": "string",
                        "description": "Tipo de ativo no GLPI. Valores: Computer, Monitor, Printer, NetworkEquipment, Phone, Peripheral",
                        "enum": [
                            "Computer",
                            "Monitor",
                            "Printer",
                            "NetworkEquipment",
                            "Phone",
                            "Peripheral",
                        ],
                    },
                    "asset_id": {"type": "integer", "description": "ID do asset"},
                },
                "required": ["asset_type", "asset_id"],
            },
            "glpi_search_assets": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Texto para buscar (Nome, Serial, Contact/Nome Alternativo, ou Nome de Usuário associado). Aceita caracteres especiais como '.' e '@' (ex: a.silva@DOMINIO)",
                    },
                    "asset_type": {
                        "type": "string",
                        "description": "Tipo de ativo no GLPI. Valores: Computer, Monitor, Printer, NetworkEquipment, Phone, Peripheral",
                        "enum": [
                            "Computer",
                            "Monitor",
                            "Printer",
                            "NetworkEquipment",
                            "Phone",
                            "Peripheral",
                        ],
                    },
                    "entity_id": {"type": "integer"},
                    "entity_name": {"type": "string"},
                    "limit": {"type": "integer", "default": 50},
                },
                "description": "Busca assets por texto livre com Smart Search v2.0: busca em múltiplos campos (Nome, Serial, Contact/Nome Alternativo, users_id). Se o usuário foi DELETADO (ex: removido do AD/LDAP), busca automaticamente nos deletados como fallback. Retorna 'smart_search_warning' quando encontrado via usuário deletado. Sempre retorna ID do asset.",
                "required": ["query"],
            },
            "glpi_list_computers": {
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "integer",
                        "description": "ID da entidade/cliente",
                    },
                    "entity_name": {
                        "type": "string",
                        "description": "Nome da entidade/cliente (ex: 'Acme', 'Example', 'ClienteX')",
                    },
                    "location_id": {
                        "type": "integer",
                        "description": "Filtrar por localização",
                    },
                    "manufacturer_id": {
                        "type": "integer",
                        "description": "Filtrar por fabricante",
                    },
                    "user_id": {
                        "type": "integer",
                        "description": "Filtrar por ID do usuário responsável",
                    },
                    "username": {
                        "type": "string",
                        "description": "Filtrar por nome do usuário",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "default": 10,
                    },
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                },
                "description": "RETORNA DADOS ENRIQUECIDOS para cada computador, incluindo o HARDWARE BASICO na propria tabela: Tipo (Notebook/Desktop), CPU, RAM com o tipo do pente (ex: '16 GB DDR4-2666'), Disco (capacidade total, SSD ou HDD, quantidade de discos) e Uso do volume principal (ex: '38% de 951 GB'). Alem de id, name, serial, memory_info, cpu_info, anydesk_id, contact, last_inventory_update, users_id, locations_id, manufacturers_id, models_id, types_id, states_id. NAO chame outra tool para saber memoria, disco ou se e notebook — ja esta aqui. Para filtrar por memoria (ex: <8GB), processe a coluna RAM do resultado.",
            },
            "glpi_get_computer_details": {
                "type": "object",
                "properties": {
                    "computer_id": {
                        "type": "integer",
                        "description": "ID do computador",
                    }
                },
                "required": ["computer_id"],
            },
            "glpi_list_monitors": {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "integer"},
                    "entity_name": {"type": "string"},
                    "limit": {"type": "integer", "default": 50},
                    "offset": {"type": "integer", "default": 0},
                },
            },
            "glpi_get_monitor": {
                "type": "object",
                "properties": {
                    "monitor_id": {"type": "integer", "description": "ID do monitor"}
                },
                "required": ["monitor_id"],
            },
            "glpi_list_software": {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "integer"},
                    "entity_name": {"type": "string"},
                    "limit": {"type": "integer", "default": 50},
                },
            },
            "glpi_get_software": {
                "type": "object",
                "properties": {
                    "software_id": {"type": "integer", "description": "ID do software"}
                },
                "required": ["software_id"],
            },
            "glpi_list_devices": {
                "type": "object",
                "properties": {
                    "device_type": {
                        "type": "string",
                        "description": "Tipo de dispositivo no GLPI. Valores: NetworkEquipment (rede), Phone (telefone), Peripheral (periférico)",
                        "enum": ["NetworkEquipment", "Phone", "Peripheral"],
                    },
                    "entity_id": {"type": "integer"},
                    "entity_name": {"type": "string"},
                    "limit": {"type": "integer", "default": 50},
                },
            },
            "glpi_get_device": {
                "type": "object",
                "properties": {
                    "device_type": {"type": "string"},
                    "device_id": {"type": "integer"},
                },
                "required": ["device_type", "device_id"],
            },
            "glpi_get_asset_reservations": {
                "type": "object",
                "properties": {
                    "asset_type": {"type": "string"},
                    "asset_id": {"type": "integer"},
                },
                "required": ["asset_type", "asset_id"],
            },
            "glpi_create_reservation": {
                "type": "object",
                "properties": {
                    "asset_type": {"type": "string"},
                    "asset_id": {"type": "integer"},
                    "start_date": {
                        "type": "string",
                        "description": "Data de início da reserva no formato ISO 8601 (AAAA-MM-DDTHH:mm:ss). Ex: 2025-03-15T09:00:00",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "Data de término da reserva no formato ISO 8601 (AAAA-MM-DDTHH:mm:ss). Ex: 2025-03-15T18:00:00",
                    },
                    "comment": {"type": "string"},
                },
                "required": ["asset_type", "asset_id", "start_date", "end_date"],
            },
            "glpi_list_reservations": {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "integer"},
                    "entity_name": {"type": "string"},
                    "limit": {"type": "integer", "default": 50},
                },
            },
            "glpi_list_reservable_items": {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "integer"},
                    "entity_name": {"type": "string"},
                    "limit": {"type": "integer", "default": 50},
                },
            },
            "glpi_update_reservation": {
                "type": "object",
                "properties": {
                    "reservation_id": {"type": "integer"},
                    "start_date": {"type": "string"},
                    "end_date": {"type": "string"},
                    "comment": {"type": "string"},
                },
                "required": ["reservation_id"],
            },
            "glpi_get_asset_stats": {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "integer"},
                    "entity_name": {"type": "string"},
                },
            },
            # ----- ADMIN -----
            "glpi_list_users": {
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "integer",
                        "description": "ID da entidade/cliente",
                    },
                    "entity_name": {
                        "type": "string",
                        "description": "Nome da entidade/cliente",
                    },
                    "group_id": {"type": "integer", "description": "ID do grupo"},
                    "profile_id": {"type": "integer", "description": "ID do perfil"},
                    "is_active": {
                        "type": "boolean",
                        "description": "Filtrar ativos/inativos",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "default": 10,
                    },
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                },
            },
            "glpi_search_users": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Login/username do usuário",
                    },
                    "firstname": {"type": "string", "description": "Nome"},
                    "realname": {"type": "string", "description": "Sobrenome"},
                    "email": {"type": "string", "description": "Email"},
                    "entity_name": {
                        "type": "string",
                        "description": "Nome da entidade/cliente para filtrar",
                    },
                    "entity_id": {
                        "type": "integer",
                        "description": "ID da entidade para filtrar",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "default": 10,
                    },
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                },
                "description": "Busca usuários por login, nome, sobrenome ou email. Retorna TODOS os campos: ID, nome completo, contatos, status ativo, localização, título, categoria, entidade, grupo, perfil, comentários, etc. FALLBACK AUTOMÁTICO: Se nenhum usuário ativo for encontrado, busca automaticamente nos DELETADOS (ex: removidos do AD/LDAP), retornando 'deleted_users_warning' e 'is_deleted: true' em cada usuário deletado.",
            },
            "glpi_get_user": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "integer", "description": "ID do usuário"}
                },
                "required": ["user_id"],
            },
            "glpi_create_user": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Login do usuário"},
                    "password": {
                        "type": "string",
                        "description": "Senha (obrigatório para authtype=1)",
                    },
                    "password2": {
                        "type": "string",
                        "description": "Confirmação da senha",
                    },
                    "firstname": {"type": "string", "description": "Primeiro nome"},
                    "realname": {"type": "string", "description": "Sobrenome"},
                    "email": {"type": "string", "description": "Email"},
                    "phone": {"type": "string", "description": "Telefone principal"},
                    "phone2": {"type": "string", "description": "Telefone secundário"},
                    "mobile": {"type": "string", "description": "Celular"},
                    "location_id": {
                        "type": "integer",
                        "description": "ID da localização",
                    },
                    "usertitle_id": {
                        "type": "integer",
                        "description": "ID do título/cargo",
                    },
                    "usercategory_id": {
                        "type": "integer",
                        "description": "ID da categoria",
                    },
                    "registration_number": {
                        "type": "string",
                        "description": "Número administrativo/matrícula",
                    },
                    "comment": {"type": "string", "description": "Comentários"},
                    "entity_id": {"type": "integer", "description": "ID da entidade"},
                    "entity_name": {
                        "type": "string",
                        "description": "Nome da entidade/cliente",
                    },
                    "profile_id": {"type": "integer", "description": "ID do perfil"},
                    "group_id": {"type": "integer", "description": "ID do grupo"},
                    "authtype": {
                        "type": "integer",
                        "description": "Tipo de autenticação no GLPI. Valores: 1 (local), 2 (email), 3 (LDAP/AD)",
                        "enum": [1, 2, 3],
                        "default": 1,
                    },
                    "is_active": {
                        "type": "boolean",
                        "description": "Status ativo",
                        "default": True,
                    },
                },
                "required": ["name"],
            },
            "glpi_update_user": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "integer", "description": "ID do usuário"},
                    "firstname": {"type": "string", "description": "Primeiro nome"},
                    "realname": {"type": "string", "description": "Sobrenome"},
                    "email": {"type": "string", "description": "Email"},
                    "phone": {"type": "string", "description": "Telefone principal"},
                    "phone2": {"type": "string", "description": "Telefone secundário"},
                    "mobile": {"type": "string", "description": "Celular"},
                    "location_id": {
                        "type": "integer",
                        "description": "ID da localização",
                    },
                    "usertitle_id": {
                        "type": "integer",
                        "description": "ID do título/cargo",
                    },
                    "usercategory_id": {
                        "type": "integer",
                        "description": "ID da categoria",
                    },
                    "registration_number": {
                        "type": "string",
                        "description": "Número administrativo/matrícula",
                    },
                    "comment": {"type": "string", "description": "Comentários"},
                    "is_active": {"type": "boolean", "description": "Status ativo"},
                },
                "required": ["user_id"],
            },
            "glpi_delete_user": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "integer", "description": "ID do usuário"}
                },
                "required": ["user_id"],
            },
            "glpi_list_groups": {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "integer"},
                    "entity_name": {"type": "string"},
                    "limit": {"type": "integer", "default": 50},
                    "offset": {"type": "integer", "default": 0},
                },
            },
            "glpi_get_group": {
                "type": "object",
                "properties": {
                    "group_id": {"type": "integer", "description": "ID do grupo"}
                },
                "required": ["group_id"],
            },
            "glpi_create_group": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Nome do grupo"},
                    "comment": {"type": "string", "description": "Descrição"},
                    "entity_id": {"type": "integer"},
                    "entity_name": {"type": "string"},
                },
                "required": ["name"],
            },
            "glpi_list_entities": {
                "type": "object",
                "properties": {
                    "parent_id": {
                        "type": "integer",
                        "description": "ID da entidade pai",
                    },
                    "limit": {"type": "integer", "default": 50},
                    "offset": {"type": "integer", "default": 0},
                },
            },
            "glpi_get_entity": {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "integer", "description": "ID da entidade"}
                },
                "required": ["entity_id"],
            },
            "glpi_list_locations": {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "integer"},
                    "entity_name": {"type": "string"},
                    "limit": {"type": "integer", "default": 50},
                    "offset": {"type": "integer", "default": 0},
                },
            },
            "glpi_get_location": {
                "type": "object",
                "properties": {
                    "location_id": {
                        "type": "integer",
                        "description": "ID da localização",
                    }
                },
                "required": ["location_id"],
            },
            # ----- WEBHOOKS -----
            "glpi_list_webhooks": {
                "type": "object",
                "properties": {
                    "is_active": {"type": "boolean"},
                    "limit": {"type": "integer", "default": 50},
                },
            },
            "glpi_get_webhook": {
                "type": "object",
                "properties": {
                    "webhook_id": {"type": "string", "description": "ID do webhook"}
                },
                "required": ["webhook_id"],
            },
            "glpi_create_webhook": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Nome do webhook"},
                    "url": {"type": "string", "description": "URL de destino"},
                    "event_type": {
                        "type": "string",
                        "description": "Tipo de evento do GLPI. Valores: ticket_created, ticket_updated, ticket_closed, ticket_deleted, asset_created, asset_updated, asset_deleted",
                        "enum": [
                            "ticket_created",
                            "ticket_updated",
                            "ticket_closed",
                            "ticket_deleted",
                            "asset_created",
                            "asset_updated",
                            "asset_deleted",
                        ],
                    },
                    "secret": {
                        "type": "string",
                        "description": "Secret para assinatura",
                    },
                },
                "required": ["name", "url", "event_type"],
            },
            "glpi_update_webhook": {
                "type": "object",
                "properties": {
                    "webhook_id": {"type": "string"},
                    "name": {"type": "string"},
                    "url": {"type": "string"},
                    "is_active": {"type": "boolean"},
                },
                "required": ["webhook_id"],
            },
            "glpi_delete_webhook": {
                "type": "object",
                "properties": {
                    "webhook_id": {"type": "string", "description": "ID do webhook"}
                },
                "required": ["webhook_id"],
            },
            "glpi_test_webhook": {
                "type": "object",
                "properties": {
                    "webhook_id": {"type": "string", "description": "ID do webhook"}
                },
                "required": ["webhook_id"],
            },
            "glpi_get_webhook_deliveries": {
                "type": "object",
                "properties": {
                    "webhook_id": {"type": "string"},
                    "limit": {"type": "integer", "default": 50},
                },
                "required": ["webhook_id"],
            },
            "glpi_trigger_webhook": {
                "type": "object",
                "properties": {
                    "event_type": {
                        "type": "string",
                        "description": "Tipo de evento para disparar no GLPI. Valores: ticket_created, ticket_updated, ticket_closed, ticket_deleted, asset_created, asset_updated, asset_deleted",
                        "enum": [
                            "ticket_created",
                            "ticket_updated",
                            "ticket_closed",
                            "ticket_deleted",
                            "asset_created",
                            "asset_updated",
                            "asset_deleted",
                        ],
                    },
                    "payload": {"type": "object", "description": "Dados do evento"},
                },
                "required": ["event_type"],
            },
            "glpi_get_webhook_stats": {"type": "object", "properties": {}},
            "glpi_enable_webhook": {
                "type": "object",
                "properties": {
                    "webhook_id": {"type": "string", "description": "ID do webhook"}
                },
                "required": ["webhook_id"],
            },
            "glpi_disable_webhook": {
                "type": "object",
                "properties": {
                    "webhook_id": {"type": "string", "description": "ID do webhook"}
                },
                "required": ["webhook_id"],
            },
            "glpi_retry_failed_deliveries": {
                "type": "object",
                "properties": {
                    "webhook_id": {"type": "string", "description": "ID do webhook"}
                },
                "required": ["webhook_id"],
            },
        }

        # Retornar schema específico ou genérico como fallback
        if tool_name in specific_schemas:
            return specific_schemas[tool_name]

        # Fallback para schemas genéricos por categoria (não recomendado)
        base_schemas = {
            "ticket": {"type": "object", "properties": {}},
            "asset": {"type": "object", "properties": {}},
            "admin": {"type": "object", "properties": {}},
            "webhook": {"type": "object", "properties": {}},
        }

        return base_schemas.get(category, {"type": "object"})

    async def handle_list_tools(self) -> Dict[str, Any]:
        """
        Handler MCP: tools/list
        Lista todas as tools disponíveis conforme JSON-RPC 2.0.

        Returns:
            Lista de tools MCP disponíveis
        """
        try:
            logger.info("MCP Handler: tools/list")

            tools_list = []
            for tool_name, tool_info in self.tools.items():
                tool_entry = {
                    "name": tool_info["name"],
                    "description": tool_info["description"],
                    "inputSchema": tool_info["input_schema"],
                }
                # SPEC-GLPI-ENHANCE-001/F03: Emit annotations in tools/list
                if "annotations" in tool_info:
                    tool_entry["annotations"] = tool_info["annotations"]
                tools_list.append(tool_entry)

            result = {
                "tools": tools_list,
                "total_count": len(tools_list),
                "categories": {
                    "tickets": len(
                        [t for t in self.tools.values() if t["category"] == "tickets"]
                    ),
                    "assets": len(
                        [t for t in self.tools.values() if t["category"] == "assets"]
                    ),
                    "admin": len(
                        [t for t in self.tools.values() if t["category"] == "admin"]
                    ),
                    "webhooks": len(
                        [t for t in self.tools.values() if t["category"] == "webhooks"]
                    ),
                },
            }

            logger.info(f"tools/list completed: {len(tools_list)} tools returned")
            return result

        except Exception as e:
            logger.error(f"tools/list error: {e}", exc_info=True)
            raise GLPIError(500, f"Failed to list tools: {str(e)}") from None

    # Domínio de escrita de cada tool consolidada, para o portão de política.
    # Tools de leitura não aparecem: ausência aqui significa "sem portão".
    _WRITE_DOMAINS = {
        "glpi_manage_ticket_operations": "tickets",
        "glpi_manage_asset_operations": "assets",
        "glpi_manage_admin_resources": "admin",
        "glpi_manage_webhook_integrations": "webhooks",
        "glpi_manage_itil_records": "itil",
    }

    # Ações que criam registro novo e, portanto, duplicam se repetidas.
    # Atualizar ou excluir duas vezes converge no mesmo estado; criar, não.
    _CREATE_LIKE_ACTIONS = frozenset({
        "create", "add_followup", "add_task", "add_document",
        "link_tickets", "link_ticket", "request_validation", "create_reservation",
    })

    # Janela de proteção contra repetição. Curta de propósito: cobre o retry do
    # cliente ou do modelo sem impedir que alguém registre, mais tarde, um
    # comentário legitimamente idêntico.
    _IDEMPOTENCY_TTL_SECONDS = 120

    def _resolve_write_operation(self, tool_name: str, arguments: Dict[str, Any]):
        """Descobre qual operação de escrita esta chamada representa.

        @MX:ANCHOR: único ponto que liga as tools à política de escrita.
        @MX:REASON: os módulos de política e idempotência existiam com testes
        completos e não eram chamados por ninguém — protegiam no papel. Ligar
        aqui, no despacho, cobre toda tool de uma vez e evita que a próxima
        tool nasça desprotegida por esquecimento.
        """
        domain = self._WRITE_DOMAINS.get(tool_name)
        if not domain:
            return None
        action = str(arguments.get("action") or "").strip().lower()
        if not action:
            return None
        # O recurso vem com nomes diferentes conforme a tool: 'resource' no
        # administrativo, 'record_type' no ITIL. Exclusão tem portão por tipo,
        # então o nome precisa chegar até aqui.
        resource = arguments.get("resource") or arguments.get("record_type")

        # Tenta primeiro o portão específico do tipo; se não houver, cai no
        # portão do domínio. Sem esse degrau, informar o tipo faria criar e
        # alterar deixarem de resolver — e uma operação que não resolve passa
        # sem portão nenhum.
        if resource:
            specific = resolve_operation(domain, action, resource)
            if specific is not None:
                return specific
        return resolve_operation(domain, action)

    async def _execute_guarded(self, operation, tool_name: str, arguments: Dict[str, Any], handler):
        """Executa uma escrita, protegendo criações contra repetição."""
        action = str(arguments.get("action") or "").strip().lower()
        if action not in self._CREATE_LIKE_ACTIONS:
            return await handler(**arguments)

        store = get_idempotency_store()
        # A chave é o próprio conteúdo da chamada: repetir a mesma criação com
        # os mesmos argumentos é exatamente o caso que precisa ser detido.
        key = json.dumps(arguments, sort_keys=True, default=str, ensure_ascii=False)

        return await store.run(
            operation.value,
            key,
            arguments,
            lambda: handler(**arguments),
            ttl_seconds=self._IDEMPOTENCY_TTL_SECONDS,
        )

    async def handle_call_tool(
        self, tool_name: str, arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Handler MCP: tools/call
        Executa uma tool específica conforme JSON-RPC 2.0.

        Args:
            tool_name: Nome da tool para executar
            arguments: Argumentos da tool

        Returns:
            Resultado da execução da tool
        """
        try:
            logger.info(f"MCP Handler: tools/call {tool_name}")

            # Verificar se tool existe
            if tool_name not in self.tools:
                raise MethodNotFoundError(tool_name)

            tool_info = self.tools[tool_name]
            handler = tool_info["handler"]

            # Sinonimos do mesmo parametro, resolvidos ANTES da validacao.
            arguments = _normalize_argument_aliases(
                tool_name, arguments, tool_info["input_schema"]
            )

            # Validar argumentos contra schema (básico)
            self._validate_arguments(tool_name, arguments, tool_info["input_schema"])

            # Portao de escrita + protecao contra repeticao, aplicados no ponto
            # de despacho para valerem para TODAS as tools de uma vez.
            operation = self._resolve_write_operation(tool_name, arguments)
            if operation is not None:
                get_write_policy().check(operation)

            # Executar tool
            start_time = datetime.now()
            if operation is not None:
                result = await self._execute_guarded(operation, tool_name, arguments, handler)
            else:
                result = await handler(**arguments)
            execution_time = (datetime.now() - start_time).total_seconds()

            # SPEC-GLPI-ENHANCE-001/F01: Interceptor Markdown centralizado
            # Pattern identico ao Hudu server.ts:388 com fallback chain de 3 niveis:
            # 1. Markdown formatado | 2. result.message | 3. JSON fallback
            markdown = await format_tool_response(tool_name, result, arguments)
            fallback_message = result.get("message", "") if isinstance(result, dict) else ""
            final_text = markdown or fallback_message or json.dumps(result, ensure_ascii=False, default=str)

            # MCP Protocol: tools/call DEVE retornar content array
            wrapped_result = {
                "content": [
                    {
                        "type": "text",
                        "text": final_text,
                    }
                ]
            }

            logger.info(f"tools/call completed: {tool_name} in {execution_time:.3f}s")
            return wrapped_result

        except (GLPIError, NotFoundError, ValidationError, SimilarityError) as e:
            # @MX:NOTE: re-raise limpo, mensagem ja esta clara no exception original
            logger.error(f"tools/call validation error for {tool_name}: {e.message}")
            raise
        except TypeError as e:
            # An argument the handler does not declare surfaces here as a Python TypeError.
            # Tell the agent which argument is wrong and what it may send instead.
            unexpected = _UNEXPECTED_KWARG.search(str(e))
            if unexpected is None:
                logger.error(f"tools/call unexpected error for {tool_name}: {e}", exc_info=True)
                raise GLPIError(500, f"Tool '{tool_name}' falhou: {str(e)}") from None
            schema = self.tools.get(tool_name, {}).get("input_schema") or {}
            accepted = ", ".join(sorted(schema.get("properties") or {})) or "(nenhum)"
            logger.error(f"tools/call unknown argument for {tool_name}: {unexpected.group(1)}")
            raise ValidationError(
                f"A tool '{tool_name}' nao aceita o argumento '{unexpected.group(1)}'. "
                f"Argumentos aceitos: {accepted}.",
                unexpected.group(1),
            ) from None
        except Exception as e:
            # @MX:NOTE: stack completo no log, mensagem unica para o LLM (Bug #9 — flatten)
            logger.error(
                f"tools/call unexpected error for {tool_name}: {e}", exc_info=True
            )
            raise GLPIError(500, f"Tool '{tool_name}' falhou: {str(e)}") from None

    def _validate_arguments(
        self, tool_name: str, arguments: Dict[str, Any], schema: Dict[str, Any]
    ):
        """
        Valida argumentos contra schema JSON: type/required/enum/minimum/maximum/minLength.

        @MX:ANCHOR: Single source of truth para validacao de input antes do dispatch.
        @MX:REASON: Bug #7 — limit=999 (schema max 50) passava por aqui sem rejeicao.
        """
        if schema.get("type") == "object" and not isinstance(arguments, dict):
            raise ValidationError("Arguments must be a JSON object", "arguments")

        properties = schema.get("properties", {}) or {}
        required = schema.get("required", []) or []

        # Required fields
        for field in required:
            if field not in arguments or arguments[field] is None:
                raise ValidationError(
                    f"Parametro '{field}' e obrigatorio. Schema da tool '{tool_name}' "
                    f"exige: {required}",
                    field,
                )

        # @MX:ANCHOR: coerce the scalar the model got the wrong way round before
        # judging it, never after.
        # @MX:REASON: glpi_search_webhook_integrations prints `| ID | 4 |` and
        # glpi_manage_webhook_integrations declared webhook_id as a string, so
        # the obvious follow-up call — webhook_id=4 — was rejected with a type
        # error and the model concluded the webhook did not exist. The same trap
        # fires in reverse whenever a model quotes an id (ticket_id="9449"). An
        # unambiguous scalar in the wrong JSON type is a notation slip, not a
        # different value; only genuinely ambiguous input still errors.
        for name, value in list(arguments.items()):
            spec = properties.get(name)
            if not isinstance(spec, dict) or value is None:
                continue
            expected = spec.get("type")
            if expected == "string" and isinstance(value, int) and not isinstance(value, bool):
                arguments[name] = str(value)
            elif expected == "integer" and isinstance(value, str):
                stripped = value.strip()
                if stripped.lstrip("-").isdigit():
                    arguments[name] = int(stripped)
            elif expected == "boolean" and isinstance(value, str):
                lowered = value.strip().lower()
                if lowered in ("true", "false"):
                    arguments[name] = lowered == "true"

        # Per-property constraints
        for name, value in arguments.items():
            if value is None:
                continue
            spec = properties.get(name)
            if not isinstance(spec, dict):
                continue

            expected_type = spec.get("type")
            if expected_type == "integer" and not isinstance(value, bool) and not isinstance(value, int):
                raise ValidationError(
                    f"Parametro '{name}' deve ser inteiro, recebido {type(value).__name__}",
                    name,
                )
            if expected_type == "number" and not isinstance(value, (int, float)) or isinstance(value, bool):
                if expected_type == "number":
                    raise ValidationError(
                        f"Parametro '{name}' deve ser numero, recebido {type(value).__name__}",
                        name,
                    )
            if expected_type == "string" and not isinstance(value, str):
                raise ValidationError(
                    f"Parametro '{name}' deve ser string, recebido {type(value).__name__}",
                    name,
                )
            if expected_type == "boolean" and not isinstance(value, bool):
                raise ValidationError(
                    f"Parametro '{name}' deve ser boolean, recebido {type(value).__name__}",
                    name,
                )

            enum = spec.get("enum")
            if enum and value not in enum:
                raise ValidationError(
                    f"Parametro '{name}'='{value}' invalido. Valores aceitos: {enum}",
                    name,
                )

            if isinstance(value, (int, float)) and not isinstance(value, bool):
                minimum = spec.get("minimum")
                maximum = spec.get("maximum")
                if minimum is not None and value < minimum:
                    raise ValidationError(
                        f"Parametro '{name}'={value} abaixo do minimo {minimum}",
                        name,
                    )
                if maximum is not None and value > maximum:
                    raise ValidationError(
                        f"Parametro '{name}'={value} acima do maximo {maximum}",
                        name,
                    )

            if isinstance(value, str):
                min_len = spec.get("minLength")
                max_len = spec.get("maxLength")
                if min_len is not None and len(value) < min_len:
                    raise ValidationError(
                        f"Parametro '{name}' precisa de pelo menos {min_len} caracteres",
                        name,
                    )
                if max_len is not None and len(value) > max_len:
                    raise ValidationError(
                        f"Parametro '{name}' excede {max_len} caracteres",
                        name,
                    )

        logger.debug(f"Arguments validated for tool: {tool_name}")

    async def handle_request(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handler principal para requisições MCP JSON-RPC 2.0.

        Args:
            request: Requisição JSON-RPC 2.0

        Returns:
            Resposta JSON-RPC 2.0
        """
        try:
            # Validar requisição JSON-RPC 2.0 básica
            if not isinstance(request, dict):
                raise InvalidRequestError("Request must be a JSON object", "request")

            # Verificar versão JSON-RPC 2.0
            if request.get("jsonrpc") != "2.0":
                raise InvalidRequestError("JSON-RPC version must be '2.0'", "jsonrpc")

            method = request.get("method")
            params = request.get("params", {})
            request_id = request.get("id")

            if not method:
                raise ValidationError("Method is required", "method")

            logger.info(f"MCP Handler: processing method {method}")

            # Roteamento para handlers específicos
            if method == "initialize":
                # SPEC-GLPI-ENHANCE-001/F05: Server Instructions + capabilities
                # @MX:NOTE: the instructions must describe the tools that were
                # actually registered, never a fixed roster.
                # @MX:REASON: announcing glpi_manage_ticket_ai_analysis while it
                # is gated off makes the model call a tool that does not exist
                # and then narrate the failure to the user as a GLPI problem.
                n_tools = len(self.tools)
                ai_on = "glpi_manage_ticket_ai_analysis" in self.tools
                n_ticket_tools = 3 if ai_on else 2
                ai_tool_line = (
                    "- glpi_manage_ticket_ai_analysis: Analise IA em 3 passos sequenciais (trigger -> get_result -> publish).\n"
                    if ai_on
                    else ""
                )
                ai_example_block = (
                    "- Analise IA de um ticket (fluxo obrigatorio em 3 passos):\n"
                    "    1) glpi_manage_ticket_ai_analysis(action='trigger', ticket_id=1234)  # retorna job_id\n"
                    "    2) glpi_manage_ticket_ai_analysis(action='get_result', job_id=<job>)  # retorna response\n"
                    "    3) glpi_manage_ticket_ai_analysis(action='publish', job_id=<job>, response=<resp>)  # publica\n"
                    if ai_on
                    else ""
                )
                result = {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "mcp-glpi", "version": "2.0.0"},
                    # prompts/resources com objeto NÃO vazio: o ContextForge v1.0.10 trata `{}` como "não suporta"
                    # e não descobre o catálogo (corrigido no main deles, PR #6758, sem release). Pela spec do MCP,
                    # `listChanged: False` significa o mesmo que `{}`.
                    "capabilities": {
                        "tools": {},
                        "prompts": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "instructions": (
                        f"Servidor MCP GLPI - Gerenciamento de chamados, ativos, usuarios, ITIL e webhooks ({n_tools} tools)\n\n"
                        "=== CATEGORIAS DE TOOLS ===\n\n"
                        f"TICKETS ({n_ticket_tools} tools):\n"
                        "- glpi_search_helpdesk_tickets: Listar/buscar chamados por status, prioridade, urgencia, tecnico, grupo, solicitante, categoria, texto e periodo. Aceita open_only e ordenacao (sort_by/order). Sem filtros = 10 mais recentes.\n"
                        "- glpi_manage_ticket_operations: Operacoes sobre UM chamado (action: get/get_by_number/create/update/delete/assign/assign_group/close/resolve/add_followup/add_task/add_document/link_tickets/request_validation/answer_validation/get_timeline/get_tasks/get_validations/get_followups/get_history/get_stats/find_similar).\n"
                        f"{ai_tool_line}\n"
                        "ATIVOS (2 tools):\n"
                        "- glpi_search_asset_inventory: Buscar equipamentos, patrimonio (scope: all/computers/monitors/software/devices/reservations/stats).\n"
                        "- glpi_manage_asset_operations: Operacoes sobre UM ativo (action: get/get_details/create/update/delete/get_reservations/create_reservation/update_reservation).\n\n"
                        "ADMIN (2 tools):\n"
                        "- glpi_search_admin_resources: Buscar usuarios, grupos, entidades, localizacoes (resource: users/groups/entities/locations).\n"
                        "- glpi_manage_admin_resources: Operacoes sobre UM recurso (resource + action: get/create/update/delete).\n\n"
                        "WEBHOOKS (2 tools):\n"
                        "- glpi_search_webhook_integrations: Listar webhooks, stats, entregas (scope: list/stats/deliveries).\n"
                        "- glpi_manage_webhook_integrations: CRUD + controle (action: get/create/update/delete/test/trigger/enable/disable/retry).\n\n"
                        "BRIDGE (4 tools):\n"
                        "- glpi_list_available_resources: Catalogo de URIs estaticas (entidades, status, categorias, prioridades).\n"
                        "- glpi_read_resource_by_uri: Le uma URI especifica (glpi://entities, glpi://ticket-status, glpi://ticket-categories, glpi://priorities).\n"
                        "- glpi_list_available_prompts: Catalogo dos 15 relatorios pre-fabricados (SLA, tendencias, produtividade, ROI).\n"
                        "- glpi_get_prompt_template: EXECUTA um relatorio nomeado e retorna DADOS reais. NAO retorna template em branco.\n\n"
                        "ITIL ALEM DO INCIDENTE (2 tools):\n"
                        "- glpi_search_itil_records: Buscar problemas, mudancas, projetos, contratos e fornecedores (record_type). Aceita count_only para so o total.\n"
                        "- glpi_manage_itil_records: Operacoes sobre UM registro ITIL (record_type + action: get/create/update/delete/add_followup/get_followups/link_ticket).\n\n"
                        "BUSCA POR CRITERIOS LIVRES (1 tool):\n"
                        "- glpi_search_records_by_criteria: Consulta livre em QUALQUER itemtype quando as tools acima nao atenderem (scope: search/count/fields). Campos por NOME; scope=fields descobre os campos disponiveis.\n\n"
                        "KNOWLEDGE (2 tools):\n"
                        "- glpi_search_knowledge_unified: PREFERIDA — busca semantica (pgvector + RRF) em chamados resolvidos + help oficial + comunidade. Use para duvidas, mensagens de erro, sintomas, how-to.\n"
                        "- glpi_search_knowledge_articles: Apenas artigos KB nativos via REST do GLPI. Use SOMENTE quando precisar especificamente da base nativa (raro). Default = unified.\n\n"
                        "=== FORMATO ===\n"
                        "- search_*: limit (padrao 10, max 50), offset, filtros especificos. Sem filtros = lista os mais recentes.\n"
                        "- manage_*: action (obrigatorio), IDs inteiros (ticket_id, asset_id, etc).\n"
                        "- Datas: aceita ISO YYYY-MM-DD, BR DD/MM/YYYY, ISO com hora, e palavras 'hoje'/'today'/'ontem'/'yesterday'/'amanha'/'tomorrow'. Normalizado automaticamente — use o formato mais natural.\n"
                        "- Todas as respostas em Markdown (tabelas e detalhes).\n\n"
                        "=== TENANT / ENTITY ===\n"
                        "- O token MCP ja fixa o cliente/tenant. NAO preencha entity_id nem entity_name "
                        "nas chamadas comuns — passe vazio que o GLPI retorna tudo do escopo do token.\n"
                        "- So passe entity_id/entity_name se o usuario pedir explicitamente para filtrar "
                        "uma sub-entidade ou filial especifica dentro do cliente.\n"
                        "- Para 'chamados de hoje', 'tickets abertos', 'ativos do cliente': chame search_* "
                        "SEM entity_id e SEM entity_name.\n\n"
                        "=== EXEMPLOS DE CHAMADA (use o formato de data mais natural — sera normalizado) ===\n"
                        "- Chamados criados hoje (forma simples com keyword):\n"
                        "    glpi_search_helpdesk_tickets(date_after='hoje', date_before='hoje')\n"
                        "- Chamados criados ontem (formato BR):\n"
                        "    glpi_search_helpdesk_tickets(date_after='ontem', date_before='ontem')\n"
                        "- Chamados em aberto (qualquer data):\n"
                        "    glpi_search_helpdesk_tickets(status='new')\n"
                        "- Chamados abertos de janeiro (formato BR DD/MM/YYYY):\n"
                        "    glpi_search_helpdesk_tickets(status='new', date_after='01/01/2026', date_before='31/01/2026', limit=50)\n"
                        "- Buscar 'impressora nao imprime' no titulo/descricao:\n"
                        "    glpi_search_helpdesk_tickets(query='impressora nao imprime')\n"
                        "- Detalhe completo do ticket 1234:\n"
                        "    glpi_manage_ticket_operations(action='get', ticket_id=1234)\n"
                        "- Abrir chamado novo:\n"
                        "    glpi_manage_ticket_operations(action='create', title='Titulo curto', description='Detalhes completos')\n"
                        "- Buscar solucao para erro de banco:\n"
                        "    glpi_search_knowledge_unified(query='ORA-00942 table does not exist')\n"
                        "- Rodar relatorio de SLA dos ultimos 30 dias:\n"
                        "    glpi_get_prompt_template(name='glpi_sla_performance', arguments={'period_days': 30})\n"
                        f"{ai_example_block}\n"
                        "=== WORKFLOWS COMUNS ===\n"
                        "- 'Quantos chamados abertos hoje?': search_helpdesk_tickets com date_after=hoje + date_before=hoje. Conte os retornados (campo 'total' do paginador).\n"
                        "- 'Encontrar solucao para erro X': PRIMEIRO tente search_knowledge_unified(query=erro). NAO use search_knowledge_articles direto.\n"
                        "- 'Atribuir ticket Y ao tecnico Z': search_admin_resources(resource='users', query='nome Z') para pegar user_id; depois manage_ticket_operations(action='assign', ticket_id=Y, user_id=<id>).\n"
                        "- 'Listar ativos do cliente': search_asset_inventory() sem entity (token ja fixa cliente).\n"
                        "- 'Tickets parecidos com o 1234': manage_ticket_operations(action='find_similar', ticket_id=1234).\n\n"
                        "=== DICAS ===\n"
                        "- Comece com search_ para descobrir recursos, depois manage_ para detalhes/acao.\n"
                        "- Use resources (glpi://entities, glpi://ticket-status) para dados estaticos.\n"
                        "- Quando em duvida sobre filtros, chame search_ SEM parametros primeiro para ver o que existe.\n\n"
                        "=== COMO USAR OS PROMPTS (glpi_get_prompt_template) ===\n"
                        "- Fluxo: 1) glpi_list_available_prompts para ver os 15 modelos e seus argumentos; "
                        "2) glpi_get_prompt_template(name=..., arguments={...}).\n"
                        "- period_days e min_occurrences sao INTEIROS em dias/ocorrencias (ex: 30, 90).\n"
                        "- entity_name aqui e opcional. Para deployments single-tenant (uma por cliente), OMITA — relatorio sai automaticamente do escopo do token.\n"
                        "- Prompts que dependem de ticket_id/username/search_term exigem esse argumento.\n"
                        "- IMPORTANTE: os prompts retornam DADOS REAIS do GLPI. Quando uma metrica nao existe "
                        "nesta instancia (custo monetario, NPS/CSAT, ROI financeiro, tempo medio por tecnico), "
                        "o prompt informa 'nao disponivel' em vez de inventar numeros. NUNCA apresente esses "
                        "campos como se fossem reais; repasse o aviso de indisponibilidade ao usuario.\n"
                        "- Prompts de checklist (onboarding, hardware_request, change_management) sao modelos "
                        "de processo (texto-guia), nao consultas de dados."
                    ),
                }
            elif method == "ping":
                # MCP ping: liveness only, answered without any GLPI credential.
                result = {}
            elif method == "tools/list":
                result = await self.handle_list_tools()
            elif method == "tools/call":
                tool_name = params.get("name")
                arguments = params.get("arguments", {})

                if not tool_name:
                    raise ValidationError("Tool name is required", "name")
                # Protocol errors: the call never became a tool execution.
                if tool_name not in self.tools:
                    raise MethodNotFoundError(tool_name)
                if arguments is None:
                    arguments = {}
                if not isinstance(arguments, dict):
                    raise ValidationError("Arguments must be a JSON object", "arguments")

                # @MX:ANCHOR: a failing tool answers INSIDE the result (isError), never as JSON-RPC error.
                # @MX:REASON: MCP separates protocol errors from tool execution errors; the model reads
                # the latter to fix its call. Gateways (ContextForge v1.0.11, measured 28/09/2026) turn an
                # upstream JSON-RPC error into "unhandled errors in a TaskGroup", so "ticket 999 does not
                # exist" or "limit must be an integer" never reached the agent.
                try:
                    result = await self.handle_call_tool(tool_name, arguments)
                except GLPIError as e:
                    result = tool_error_result(describe_failure(e))
            elif method == "resources/list":
                # SPEC-GLPI-ENHANCE-001/F06: MCP Resources
                from src.resources import list_resources
                result = {"resources": list_resources()}
            elif method == "resources/read":
                # SPEC-GLPI-ENHANCE-001/F06: Read specific resource.
                # read_resource uses glpi_client internally (handles auth via
                # SessionManager context vars), so we don't need to pass a session.
                from src.resources import read_resource
                uri = params.get("uri", "")
                try:
                    resource_content = await read_resource(uri)
                    result = {"contents": [resource_content]}
                except ValueError as e:
                    raise InvalidRequestError(str(e))
            elif method == "prompts/list":
                # SPEC-GLPI-ENHANCE-001/F07: Native prompts/list via PROMPTS_CATALOG
                from src.prompts_handlers.prompts import PROMPTS_CATALOG
                result = {"prompts": PROMPTS_CATALOG}
            elif method == "prompts/get":
                # SPEC-GLPI-ENHANCE-001/F07: Native prompts/get via handler
                from src.prompts_handlers.prompts import (
                    PROMPTS_CATALOG, TEMPLATE_ONLY_PROMPTS, credential_guide, handle_get_prompt,
                )
                from src.auth.session_manager import session_manager
                prompt_name = params.get("name")
                prompt_args = params.get("arguments") or {}
                prompt_cfg = next((p for p in PROMPTS_CATALOG if p["name"] == prompt_name), None)
                missing_required = [
                    a["name"] for a in (prompt_cfg or {}).get("arguments", [])
                    if a.get("required") and a["name"] not in prompt_args
                ]
                # @MX:ANCHOR: a data prompt without the caller's credential answers with a guide.
                # @MX:REASON: ContextForge calls prompts/get without the client's x-glpi-* headers
                # (measured 28/09/2026): 6 prompts failed and 4 printed fake zeros. Unknown names and
                # missing required arguments still go to the handler, which reports them.
                if (settings.credencial_por_requisicao and prompt_cfg is not None
                        and not missing_required
                        and prompt_name not in TEMPLATE_ONLY_PROMPTS
                        and not session_manager.has_request_credential()):
                    prompt_result = credential_guide(prompt_name, prompt_args)
                else:
                    prompt_result = await handle_get_prompt(name=prompt_name, arguments=prompt_args)
                result = {
                    "messages": [
                        {
                            "role": "user",
                            "content": {
                                "type": "text",
                                "text": json.dumps(prompt_result, ensure_ascii=False, default=str) if isinstance(prompt_result, dict) else str(prompt_result),
                            },
                        }
                    ]
                }
            elif method == "notifications/initialized" or method == "initialized":
                # MCP Protocol: confirmação de inicialização (notificação, retorna vazio)
                result = {}
            else:
                raise MethodNotFoundError(method)

            # Construir resposta JSON-RPC 2.0
            response = {"jsonrpc": "2.0", "id": request_id, "result": result}

            logger.info(f"MCP Handler: method {method} completed successfully")
            return response

        except (
            GLPIError,
            NotFoundError,
            ValidationError,
            SimilarityError,
            MethodNotFoundError,
        ) as e:
            # Erros esperados - mapear para JSON-RPC error
            error_response = {
                "jsonrpc": "2.0",
                "id": request.get("id"),
                "error": {
                    "code": e.code
                    if hasattr(e, "code") and e.code < 0
                    else HTTP_TO_JSONRPC.get(e.code, -32603)
                    if hasattr(e, "code")
                    else -32603,
                    "message": e.message,
                    "data": {"type": type(e).__name__, "details": str(e)},
                },
            }

            logger.error(f"MCP Handler error: {e.message}")
            return error_response

        except Exception as e:
            # Erros inesperados
            error_response = {
                "jsonrpc": "2.0",
                "id": request.get("id"),
                "error": {
                    "code": -32603,
                    "message": "Internal error",
                    "data": {"type": "InternalServerError", "details": str(e)},
                },
            }

            logger.error(f"MCP Handler unexpected error: {e}")
            return error_response

    def get_tool_info(self, tool_name: str) -> Optional[Dict[str, Any]]:
        """
        Obtém informações de uma tool específica.

        Args:
            tool_name: Nome da tool

        Returns:
            Informações da tool ou None se não existir
        """
        return self.tools.get(tool_name)

    def get_tools_by_category(self, category: str) -> List[Dict[str, Any]]:
        """
        Obtém tools por categoria.

        Args:
            category: Categoria (tickets, assets, admin, webhooks)

        Returns:
            Lista de tools da categoria
        """
        return [tool for tool in self.tools.values() if tool["category"] == category]

    def get_handler_stats(self) -> Dict[str, Any]:
        """
        Obtém estatísticas do handler.

        Returns:
            Estatísticas detalhadas
        """
        categories = {}
        for tool in self.tools.values():
            category = tool["category"]
            categories[category] = categories.get(category, 0) + 1

        return {
            "total_tools": len(self.tools),
            "categories": categories,
            "available_methods": ["tools/list", "tools/call"],
            "protocol": "JSON-RPC 2.0",
            "last_updated": datetime.now().isoformat(),
        }


# Instância global do handler MCP
mcp_handler = MCPHandler()

# Alias de compatibilidade legado
ToolHandler = MCPHandler

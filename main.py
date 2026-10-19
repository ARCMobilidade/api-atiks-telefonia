"""
glpi_sync.py
============
Sincroniza linhas telefônicas de um endpoint web para o GLPI v10.0.7 via API REST.
Execução: 2x por semana via Agendador de Tarefas (Windows) ou CRON (Linux).

Credenciais e URLs: edite o arquivo config.py antes de usar.
"""

import requests
import logging
import sys
from config import (
    ENDPOINT_URL,
    ENDPOINT_HEADERS,
    GLPI_URL,
    GLPI_APP_TOKEN,
    GLPI_USER_TOKEN,
)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("glpi_sync.log", encoding="utf-8"),
    ],
)
log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Sessão GLPI
# ---------------------------------------------------------------------------

def glpi_init_session() -> str:
    """Inicia sessão na API do GLPI e retorna o session_token."""
    url = f"{GLPI_URL}/initSession?get_full_session=true"
    headers = {
        "Content-Type": "application/json",
        "App-Token": GLPI_APP_TOKEN,
        "Authorization": f"user_token {GLPI_USER_TOKEN}",
    }
    resp = requests.get(url, headers=headers)
    resp.raise_for_status()
    token = resp.json()["session_token"]
    log.info("Sessão GLPI iniciada.")
    return token


def glpi_kill_session(session_token: str) -> None:
    """Encerra a sessão na API do GLPI."""
    url = f"{GLPI_URL}/killSession"
    headers = _headers(session_token)
    requests.get(url, headers=headers)
    log.info("Sessão GLPI encerrada.")


def _headers(session_token: str) -> dict:
    return {
        "Content-Type": "application/json",
        "App-Token": GLPI_APP_TOKEN,
        "Session-Token": session_token,
    }


# ---------------------------------------------------------------------------
# Helpers de API GLPI
# ---------------------------------------------------------------------------

def glpi_search(endpoint: str, field: int, value: str, session_token: str) -> list:
    """
    Busca registros no GLPI por um campo específico.
    Retorna lista de dicts (pode ser vazia).
    """
    url = f"{GLPI_URL}/{endpoint}"
    params = {
        "criteria[0][field]": field,
        "criteria[0][searchtype]": "equals",
        "criteria[0][value]": value,
        "forcedisplay[0]": 2,   # campo 'name'
        "range": "0-1",
    }
    resp = requests.get(url, headers=_headers(session_token), params=params)
    if resp.status_code == 206 or resp.status_code == 200:
        data = resp.json()
        return data.get("data", [])
    return []


def glpi_create(endpoint: str, payload: dict, session_token: str) -> int:
    """Cria um registro no GLPI e retorna o ID criado."""
    url = f"{GLPI_URL}/{endpoint}"
    resp = requests.post(url, headers=_headers(session_token), json={"input": payload})
    resp.raise_for_status()
    result = resp.json()
    # A API retorna {"id": N} ou [{"id": N, ...}]
    if isinstance(result, list):
        return result[0]["id"]
    return result["id"]


def glpi_update(endpoint: str, item_id: int, payload: dict, session_token: str) -> None:
    """Atualiza um registro existente no GLPI."""
    url = f"{GLPI_URL}/{endpoint}/{item_id}"
    payload["id"] = item_id
    resp = requests.put(url, headers=_headers(session_token), json={"input": payload})
    resp.raise_for_status()


def glpi_get_all(endpoint: str, session_token: str) -> list:
    """
    Retorna todos os registros de um endpoint paginando automaticamente.
    Usado para carregar caches de tabelas auxiliares.
    """
    results = []
    start = 0
    page_size = 100
    while True:
        url = f"{GLPI_URL}/{endpoint}"
        params = {"range": f"{start}-{start + page_size - 1}"}
        resp = requests.get(url, headers=_headers(session_token), params=params)
        if resp.status_code == 404:
            break  # sem registros
        if resp.status_code not in (200, 206):
            break
        data = resp.json()
        if not data:
            break
        results.extend(data)
        if len(data) < page_size:
            break
        start += page_size
    return results


# ---------------------------------------------------------------------------
# Cache de tabelas auxiliares
# ---------------------------------------------------------------------------

class AuxCache:
    """
    Mantém um cache em memória de tabelas auxiliares para evitar N+1 consultas.
    Estrutura: { "nome_normalizado": id_glpi }
    """

    def __init__(self, session_token: str):
        self.session_token = session_token
        self._caches: dict[str, dict] = {}

    def _load(self, endpoint: str, name_field: str = "name") -> dict:
        if endpoint not in self._caches:
            items = glpi_get_all(endpoint, self.session_token)
            self._caches[endpoint] = {
                str(item.get(name_field, "")).strip().lower(): item["id"]
                for item in items
                if item.get(name_field)
            }
            log.debug("Cache '%s' carregado: %d registros.", endpoint, len(self._caches[endpoint]))
        return self._caches[endpoint]

    def get_or_create(self, endpoint: str, name: str, extra_fields: dict | None = None) -> int:
        """
        Retorna o ID do registro com 'name' no endpoint.
        Se não existir, cria e atualiza o cache.
        """
        if not name or str(name).strip() == "":
            return 0  # 0 = sem valor no GLPI

        cache = self._load(endpoint)
        key = str(name).strip().lower()

        if key in cache:
            return cache[key]

        # Criar novo registro
        payload = {"name": str(name).strip()}
        if extra_fields:
            payload.update(extra_fields)

        new_id = glpi_create(endpoint, payload, self.session_token)
        cache[key] = new_id
        log.info("Criado em '%s': '%s' (id=%d).", endpoint, name, new_id)
        return new_id


# ---------------------------------------------------------------------------
# Mapeamento de campos
# ---------------------------------------------------------------------------

def build_comments(rec: dict) -> str:
    return (
        f"Identificador: {rec.get('id_linha', '')}\n"
        f"Fatura: {rec.get('fatura', '')}\n"
        f"Valor fatura: R${rec.get('valor_plano', '')}\n"
        f"ICCID Chip: {rec.get('iccid', '')}\n"
        f"Data de vigência: {rec.get('datainicio', '')} a {rec.get('datafim', '')}\n"
        f"Fidelidade: {rec.get('tempofidelidade', '')} meses\n"
        f"Foi devolvido?: {rec.get('devolvido', '')}"        
    )


def map_record(rec: dict, aux: AuxCache) -> dict:
    """Converte um registro do endpoint no payload para glpi_lines."""
    return {
        # Nome = id_linha (chave primária do endpoint)
        "name": str(rec.get("id_linha", "")),

        # Grupos (tabela auxiliar: glpi_groups)
        "groups_id": aux.get_or_create("Group", rec.get("departamento", "")),

        # Estado (tabela auxiliar: state — campo 'states_id' em Line)
        "states_id": aux.get_or_create("State", rec.get("status", "")),

        # Número do chamador
        "caller_num": str(rec.get("linha", "")),

        # Operadores de linha (tabela auxiliar: glpi_lineoperators)
        "lineoperators_id": aux.get_or_create("LineOperator", rec.get("contrato", "")),

        # Tipos de linha (tabela auxiliar: glpi_linetypes)
        "linetypes_id": aux.get_or_create("LineType", rec.get("plano_linha", "")),

        # Nome do chamador
        "caller_name": str(rec.get("usuario", "")),

        # Comentários compostos
        "comment": build_comments(rec),
    }


# ---------------------------------------------------------------------------
# Lógica principal de sincronização
# ---------------------------------------------------------------------------
def fetch_source_data() -> dict:
    """Busca os dados do endpoint externo."""
    log.info("Buscando dados do endpoint: %s", ENDPOINT_URL)
    resp = requests.get(ENDPOINT_URL, headers=ENDPOINT_HEADERS, timeout=60)
    resp.raise_for_status()
    data = resp.json()
    log.info("Registros recebidos: %d", len(data))
    return data


def load_existing_lines(session_token: str) -> dict:
    """
    Carrega todas as linhas existentes no GLPI.
    Retorna dict: { name (= id_linha): glpi_id }
    """
    items = glpi_get_all("Line", session_token)
    result = {str(item.get("name", "")).strip(): item["id"] for item in items if item.get("name")}
    log.info("Linhas existentes no GLPI: %d", len(result))
    return result


def sync(session_token: str) -> None:
    source = fetch_source_data()
    existing = load_existing_lines(session_token)
    aux = AuxCache(session_token)

    created = updated = skipped = 0

    for key, rec in source.items():
        id_linha = str(rec.get("id_linha", key)).strip()
        numero_linha = str(rec.get("linha", "")).strip()

        if len(numero_linha) != 11:
            log.warning(
                "Linha '%s' ignorada: telefone '%s' possui %d caracteres; esperado: 11.",
                id_linha,
                numero_linha,
                len(numero_linha),
            )
            skipped += 1
            continue

        # Remove espaços externos do número antes de enviá-lo ao GLPI.
        rec = {**rec, "linha": numero_linha}

        try:
            payload = map_record(rec, aux)
        except Exception as exc:
            log.warning("Erro ao mapear registro '%s': %s", id_linha, exc)
            skipped += 1
            continue

        if id_linha in existing:
            glpi_id = existing[id_linha]
            try:
                glpi_update("Line", glpi_id, payload, session_token)
                updated += 1
                log.debug("Atualizado: %s (glpi_id=%d).", id_linha, glpi_id)
            except Exception as exc:
                log.error("Falha ao atualizar '%s' (glpi_id=%d): %s", id_linha, glpi_id, exc)
                skipped += 1
        else:
            try:
                new_id = glpi_create("Line", payload, session_token)
                existing[id_linha] = new_id  # evitar duplicata no mesmo ciclo
                created += 1
                log.debug("Criado: %s (glpi_id=%d).", id_linha, new_id)
            except Exception as exc:
                log.error("Falha ao criar '%s': %s", id_linha, exc)
                skipped += 1

    log.info("Sincronização concluída — criados: %d | atualizados: %d | ignorados: %d",
             created, updated, skipped)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    session_token = glpi_init_session()
    try:
        sync(session_token)
    finally:
        glpi_kill_session(session_token)


if __name__ == "__main__":
    main()

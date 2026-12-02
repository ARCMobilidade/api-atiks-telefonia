"""
glpi_sync.py
============
Sincroniza linhas telefônicas de um endpoint web para o GLPI v10.0.7 via API REST.
Execução: 2x por semana via Agendador de Tarefas (Windows) ou CRON (Linux).

Credenciais e URLs: edite o arquivo config.py antes de usar.
"""

import csv
import json
import re
import requests
import logging
import sys
from datetime import date
from dataclasses import dataclass
from io import BytesIO, StringIO
from pathlib import PurePosixPath, PureWindowsPath
import unicodedata
from urllib.parse import parse_qsl, urlencode, unquote, urlparse, urlunparse
import config as app_config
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


@dataclass(frozen=True)
class ConsumptionFile:
    """Metadados de um arquivo de consumo retornado pela API."""

    description: str
    url: str

    @classmethod
    def from_api(cls, item: dict) -> "ConsumptionFile":
        description = str(item.get("Descricao", "")).strip()
        url = str(item.get("Arquivo", "")).strip()
        if not description or not url:
            raise ValueError("O item precisa conter 'Descricao' e 'Arquivo'.")
        return cls(description=description, url=url)

    @property
    def filename(self) -> str:
        """Nome seguro do arquivo, preservando a extensão indicada pela URL."""
        path = unquote(urlparse(self.url).path)
        remote_name = PureWindowsPath(path).name or PurePosixPath(path).name
        extension = PurePosixPath(remote_name).suffix
        safe_description = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", self.description).strip(" .")
        return f"{safe_description or 'arquivo'}{extension}"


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


def _consumption_reference_months(today: date | None = None) -> list[str]:
    """Retorna mês atual e anterior no formato mm/YYYY."""
    today = today or date.today()
    current = f"{today.month:02d}/{today.year:04d}"
    previous_month = 12 if today.month == 1 else today.month - 1
    previous_year = today.year - 1 if today.month == 1 else today.year
    previous = f"{previous_month:02d}/{previous_year:04d}"
    return [current, previous]


def _consumption_url_for_month(endpoint_url: str, month_ref: str) -> str:
    """Substitui ou inclui mesref preservando os parâmetros fixos da URL."""
    parsed = urlparse(endpoint_url)
    query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
             if key.casefold() != "mesref"]
    query.append(("mesref", month_ref))
    return urlunparse(parsed._replace(query=urlencode(query)))


def fetch_consumption_files() -> list[ConsumptionFile]:
    """Busca os arquivos de consumo do mês atual e do mês anterior."""
    endpoint_url = str(getattr(app_config, "CONSUMPTION_FILES_URL", "") or "").strip()
    if not endpoint_url:
        log.info("URL de arquivos de consumo não configurada; etapa ignorada.")
        return []

    headers = getattr(app_config, "CONSUMPTION_FILES_HEADERS", ENDPOINT_HEADERS)
    files = []
    for month_ref in _consumption_reference_months():
        url = _consumption_url_for_month(endpoint_url, month_ref)
        response = requests.get(url, headers=headers, timeout=60)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, list):
            raise ValueError(f"A API de consumo para mesref={month_ref} deve retornar um array de arquivos.")

        for index, item in enumerate(data):
            try:
                files.append(ConsumptionFile.from_api(item))
            except (AttributeError, TypeError, ValueError) as exc:
                log.warning(
                    "Arquivo de consumo na posição %d para mesref=%s ignorado: %s",
                    index,
                    month_ref,
                    exc,
                )
        log.info("Arquivos recebidos para mesref=%s: %d", month_ref, len(data))

    log.info("Arquivos de consumo recebidos: %d", len(files))
    return files


def _document_upload_headers(session_token: str) -> dict:
    headers = _headers(session_token).copy()
    # requests precisa gerar o boundary de multipart/form-data.
    headers.pop("Content-Type", None)
    return headers


def glpi_upload_document(
    consumption_file: ConsumptionFile,
    content: bytes,
    session_token: str,
    category_id: int | None = None,
) -> int:
    """Cria um Document no GLPI com o nome vindo de Descricao."""
    item = {"name": consumption_file.description}
    if category_id is not None:
        item["documentcategories_id"] = category_id
    manifest = {"input": {**item, "_filename": [consumption_file.filename]}}
    files = {
        "uploadManifest": (None, json.dumps(manifest, ensure_ascii=False), "application/json"),
        "filename[0]": (consumption_file.filename, BytesIO(content), "application/octet-stream"),
    }
    response = requests.post(
        f"{GLPI_URL}/Document/",
        headers=_document_upload_headers(session_token),
        files=files,
        timeout=120,
    )
    response.raise_for_status()
    result = response.json()
    if isinstance(result, list):
        result = result[0]
    return int(result["id"])


def glpi_update_document(
    document_id: int,
    consumption_file: ConsumptionFile,
    content: bytes,
    session_token: str,
    category_id: int | None = None,
) -> None:
    """Substitui o arquivo de um Document existente, preservando seus vínculos."""
    item = {
        "id": document_id,
        "name": consumption_file.description,
        "current_filepath": "",
        "_filename": [consumption_file.filename],
    }
    if category_id is not None:
        item["documentcategories_id"] = category_id
    manifest = {"input": item}
    files = {
        "uploadManifest": (None, json.dumps(manifest, ensure_ascii=False), "application/json"),
        "filename[0]": (consumption_file.filename, BytesIO(content), "application/octet-stream"),
    }
    response = requests.put(
        f"{GLPI_URL}/Document/{document_id}",
        headers=_document_upload_headers(session_token),
        files=files,
        timeout=120,
    )
    response.raise_for_status()
    if response.status_code == 207:
        results = response.json()
        if isinstance(results, list) and not any(
            result.get(str(document_id)) is True for result in results if isinstance(result, dict)
        ):
            raise RuntimeError(f"O GLPI não confirmou a atualização do documento {document_id}.")


def glpi_link_document_to_line(document_id: int, line_id: int, session_token: str) -> None:
    """Associa o documento a uma linha telefônica no GLPI."""
    glpi_create(
        "Document_Item",
        {"documents_id": document_id, "itemtype": "Line", "items_id": line_id},
        session_token,
    )


def _find_document_category_id(session_token: str, category_name: str) -> int | None:
    categories = glpi_get_all("DocumentCategory", session_token)
    normalized_name = category_name.strip().casefold()
    for category in categories:
        if str(category.get("name", "")).strip().casefold() == normalized_name:
            return int(category["id"])
    try:
        category_id = glpi_create("DocumentCategory", {"name": category_name}, session_token)
        log.info("Categoria de documentos '%s' criada no GLPI (id=%d).", category_name, category_id)
        return category_id
    except Exception as exc:
        log.warning("Categoria de documentos '%s' não encontrada nem criada: %s", category_name, exc)
        return None


def _line_ids_by_phone(session_token: str) -> dict[str, int]:
    """Mapeia telefones cadastrados (caller_num) para IDs de Line no GLPI."""
    result = {}
    for line in glpi_get_all("Line", session_token):
        phone = re.sub(r"\D", "", str(line.get("caller_num", "")))
        if len(phone) == 11 and line.get("id") is not None:
            result[phone] = int(line["id"])
    return result


def _phones_from_usage_csv(content: bytes) -> set[str]:
    """Extrai números da coluna Tel. Origem dos CSVs de consumo conhecidos."""
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("cp1252", errors="replace")

    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=";,\t")
    except csv.Error:
        dialect = None

    reader = (
        csv.reader(StringIO(text), dialect)
        if dialect is not None
        else csv.reader(StringIO(text), delimiter=";")
    )
    try:
        headers = next(reader)
    except StopIteration:
        return set()

    def normalize(value: str) -> str:
        decomposed = unicodedata.normalize("NFKD", value.strip().casefold())
        return "".join(char for char in decomposed if not unicodedata.combining(char))

    source_column = next(
        (index for index, header in enumerate(headers)
         if normalize(header).replace(".", "") in {"tel origem", "telefone origem"}),
        None,
    )
    if source_column is None:
        return set()

    phones = set()
    for row in reader:
        if source_column >= len(row):
            continue
        phone = re.sub(r"\D", "", row[source_column])
        if len(phone) == 11:
            phones.add(phone)
    return phones


def sync_consumption_files(session_token: str) -> None:
    """Baixa os arquivos da API e os envia ao GLPI como documentos."""
    consumption_files = fetch_consumption_files()
    if not consumption_files:
        return

    category_name = getattr(app_config, "CONSUMPTION_DOCUMENT_CATEGORY", "Contratos")
    category_id = _find_document_category_id(session_token, category_name)
    if category_id is None:
        log.warning(
            "Categoria de documentos '%s' não encontrada no GLPI; documentos serão enviados sem categoria.",
            category_name,
        )

    existing_documents = {
        str(document.get("name", "")).strip().casefold(): document
        for document in glpi_get_all("Document", session_token)
        if document.get("name") and document.get("id") is not None
    }
    line_ids_by_phone = _line_ids_by_phone(session_token)
    created = updated = linked = skipped = 0

    for consumption_file in consumption_files:
        key = consumption_file.description.casefold()
        try:
            download = requests.get(consumption_file.url, timeout=120)
            download.raise_for_status()
            file_content = download.content
            existing_document = existing_documents.get(key)
            if existing_document:
                document_id = int(existing_document["id"])
                glpi_update_document(
                    document_id, consumption_file, file_content, session_token, category_id
                )
                updated += 1
                log.info("Documento atualizado no GLPI: %s", consumption_file.description)
            else:
                document_id = glpi_upload_document(
                    consumption_file, file_content, session_token, category_id
                )
                created += 1
                existing_documents[key] = {"id": document_id, "name": consumption_file.description}

            phones = set(re.findall(r"(?<!\d)\d{11}(?!\d)", consumption_file.description))
            if consumption_file.filename.casefold().endswith(".csv"):
                phones.update(_phones_from_usage_csv(file_content))
            matching_line_ids = {line_ids_by_phone[phone] for phone in phones if phone in line_ids_by_phone}
            # Os vínculos existentes são mantidos ao substituir um documento.
            line_ids_to_link = matching_line_ids if existing_document is None else set()
            for line_id in line_ids_to_link:
                try:
                    glpi_link_document_to_line(document_id, line_id, session_token)
                    linked += 1
                except Exception as exc:
                    log.warning(
                        "Documento '%s' enviado, mas não foi possível vinculá-lo à linha %d: %s",
                        consumption_file.description,
                        line_id,
                        exc,
                    )

            if not matching_line_ids and category_id is not None:
                log.info(
                    "Documento '%s' mantido na categoria '%s'; nenhuma linha correspondente foi identificada.",
                    consumption_file.description,
                    category_name,
                )
            elif not matching_line_ids:
                log.warning(
                    "Documento '%s' enviado sem vínculo: não foi possível identificar uma linha e a categoria '%s' não existe no GLPI.",
                    consumption_file.description,
                    category_name,
                )
        except Exception as exc:
            log.error("Falha ao processar arquivo '%s': %s", consumption_file.description, exc)
            skipped += 1

    log.info(
        "Arquivos de consumo concluídos — enviados: %d | atualizados: %d | vínculos com linhas: %d | ignorados: %d",
        created,
        updated,
        linked,
        skipped,
    )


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
        sync_consumption_files(session_token)
    finally:
        glpi_kill_session(session_token)


if __name__ == "__main__":
    main()

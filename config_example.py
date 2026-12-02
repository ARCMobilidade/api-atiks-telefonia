# config.py
# ==========
# !! PREENCHA AS CREDENCIAIS ABAIXO ANTES DE EXECUTAR O SCRIPT !!

# ---------------------------------------------------------------------------
# Endpoint externo (fonte dos dados JSON)
# ---------------------------------------------------------------------------

# URL completa do endpoint que retorna os dados de linhas telefônicas
ENDPOINT_URL = "https://SEU_ENDPOINT_AQUI/api/linhas"

# Cabeçalhos adicionais para autenticação no endpoint externo (se necessário)
# Exemplo com Bearer token:  {"Authorization": "Bearer SEU_TOKEN"}
# Sem autenticação:           {}
ENDPOINT_HEADERS = {}

# URL base da API de consumo. O script acrescenta mesref=mm/YYYY em cada consulta.
CONSUMPTION_FILES_URL = (
    "https://portal.atiks.com.br/webcall/api/arquivo-movel/"
    "?access_token=SEU_ACCESS_TOKEN&empresa=arc&usuario=api_arc"
    "&central=1&new=1&return=json&action=getFile"
)
CONSUMPTION_FILES_HEADERS = ENDPOINT_HEADERS

# Categoria de documentos do GLPI usada quando não for possível vincular
# o arquivo a uma linha telefônica correspondente.
CONSUMPTION_DOCUMENT_CATEGORY = "Contratos"

# ---------------------------------------------------------------------------
# GLPI
# ---------------------------------------------------------------------------

# URL base da API REST do GLPI — sem barra no final
# Exemplo: "http://192.168.1.10/glpi/apirest.php"
GLPI_URL = "http://SEU_SERVIDOR_GLPI/apirest.php"

# App-Token: gerado em Configuração > Geral > API no GLPI
GLPI_APP_TOKEN = "SEU_APP_TOKEN_AQUI"

# User-Token: gerado no perfil do usuário da API no GLPI
GLPI_USER_TOKEN = "SEU_USER_TOKEN_AQUI"

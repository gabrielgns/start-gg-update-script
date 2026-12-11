# Start.gg Ranking Script (`sync_startgg.py`)

Script em Python para sincronizar o Top 3 (1º, 2º e 3º lugar) de torneios do **start.gg** para uma planilha do **Google Sheets**, mantendo uma aba de histórico (`_Historico`) e uma aba de ranking consolidado por jogo.

## Pré-requisitos

- **Python 3.10+**
- **Token da API do start.gg** (Developer Settings no start.gg)
- **Conta de Serviço (Service Account) no Google Cloud**:
  1. Ative a **Google Sheets API** no projeto do Google Cloud.
  2. Crie uma Service Account e baixe o arquivo JSON de credenciais (`credentials.json`).
  3. Compartilhe a planilha do Google Sheets com o e-mail da Service Account com permissão de **Editor**.

## Instalação (Windows PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Configuração

Crie um arquivo `.env` na raiz do projeto com as variáveis abaixo:

```env
STARTGG_TOKEN=seu_token_do_startgg
SPREADSHEET_ID=id_da_planilha_do_google_sheets
GOOGLE_CREDENTIALS_FILE=credentials.json
```

- `SPREADSHEET_ID`: trecho da URL da planilha entre `/d/` e `/edit`.
- `GOOGLE_CREDENTIALS_FILE`: opcional; se omitido, usa `credentials.json` na raiz do projeto.
- `STARTGG_TOKEN`: obrigatório ao sincronizar torneios; dispensado ao rodar apenas `--rebuild`.

> **Aviso de segurança:** Nunca versione os arquivos `.env` e `credentials.json`. Eles já estão listados no `.gitignore`.

## Como usar

Sincronizar um torneio (por URL completa ou slug):

```powershell
python sync_startgg.py https://www.start.gg/tournament/meu-torneio
python sync_startgg.py meu-torneio
```

Sincronizar múltiplos torneios em sequência:

```powershell
python sync_startgg.py torneio-janeiro torneio-fevereiro
```

Recalcular todas as abas de jogos apenas a partir da aba `_Historico` (sem consultar o start.gg):

```powershell
python sync_startgg.py --rebuild
```

## Estrutura e regras do ranking

- **Aba `_Historico`**: armazena todos os pódios importados (`tournament_id`, `tournament_slug`, `tournament_name`, `event_id`, `game_name`, `placement`, `player_id`, `gamer_tag`). Ao reimportar um torneio, seus registros anteriores são substituídos pelo `tournament_id`.
- **Identidade do jogador**: utiliza o `player.id` global do start.gg para manter a contagem unificada mesmo que o jogador mude de nick ou tag de equipe, exibindo sempre o `gamerTag` do evento mais recente.
- **Critérios de ordenação por jogo**:
  1. Mais `1º Lugar`
  2. Mais `2º Lugar`
  3. Mais `3º Lugar`
  4. Ordem alfabética do `gamerTag` (case-insensitive)

import argparse
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import gspread
import requests
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials

STARTGG_API_URL = "https://api.start.gg/gql/alpha"
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
HISTORY_SHEET_NAME = "_Historico"
HISTORY_HEADERS = [
    "tournament_id",
    "tournament_slug",
    "tournament_name",
    "event_id",
    "game_name",
    "placement",
    "player_id",
    "gamer_tag",
]
RANKING_HEADERS = [
    "Posição",
    "Jogador",
    "1º Lugar",
    "2º Lugar",
    "3º Lugar",
    "Total Pódios",
]
VALID_PLACEMENTS = (1, 2, 3)
DEFAULT_WORKSHEET_ROWS = 200
HISTORY_MIN_ROWS = 1000

TOURNAMENT_TOP3_QUERY = """
query TournamentTop3($slug: String!) {
  tournament(slug: $slug) {
    id
    name
    slug
    events {
      id
      name
      videogame {
        id
        name
      }
      standings(query: { perPage: 3, page: 1 }) {
        nodes {
          placement
          entrant {
            id
            name
            participants {
              id
              gamerTag
              player {
                id
                gamerTag
              }
            }
          }
        }
      }
    }
  }
}
"""


@dataclass(frozen=True)
class Config:
    """Configurações carregadas das variáveis de ambiente."""

    spreadsheet_id: str
    creds_file: str
    startgg_token: str | None


@dataclass(frozen=True)
class PodiumEntry:
    """Registro imutável de uma colocação no pódio em um evento."""

    tournament_id: int
    tournament_slug: str
    tournament_name: str
    event_id: int
    game_name: str
    placement: int
    player_id: str
    gamer_tag: str

    def to_row(self) -> list[Any]:
        return [
            self.tournament_id,
            self.tournament_slug,
            self.tournament_name,
            self.event_id,
            self.game_name,
            self.placement,
            self.player_id,
            self.gamer_tag,
        ]

    @classmethod
    def from_row(cls, row: list[str], row_number: int | None = None) -> "PodiumEntry":
        location = f" na linha {row_number}" if row_number is not None else ""
        if len(row) < 8:
            raise ValueError(
                f"Linha inválida em {HISTORY_SHEET_NAME}{location}: "
                f"esperadas 8 colunas, encontradas {len(row)}."
            )

        try:
            tournament_id = int(row[0].strip())
            event_id = int(row[3].strip())
            placement = int(row[5].strip())
        except ValueError as exc:
            raise ValueError(
                f"Valor numérico inválido em {HISTORY_SHEET_NAME}{location}: {exc}"
            ) from exc

        if placement not in VALID_PLACEMENTS:
            raise ValueError(
                f"Colocação inválida ({placement}) em {HISTORY_SHEET_NAME}{location}: "
                f"esperado 1, 2 ou 3."
            )

        return cls(
            tournament_id=tournament_id,
            tournament_slug=row[1].strip(),
            tournament_name=row[2].strip(),
            event_id=event_id,
            game_name=row[4].strip(),
            placement=placement,
            player_id=row[6].strip(),
            gamer_tag=row[7].strip(),
        )


@dataclass
class PlayerStats:
    """Estatísticas acumuladas de pódio de um jogador em um jogo."""

    gamer_tag: str
    top1: int = 0
    top2: int = 0
    top3: int = 0

    @property
    def total(self) -> int:
        return self.top1 + self.top2 + self.top3

    def record_placement(self, placement: int) -> None:
        if placement == 1:
            self.top1 += 1
        elif placement == 2:
            self.top2 += 1
        elif placement == 3:
            self.top3 += 1
        else:
            raise ValueError(f"Colocação inválida para contagem: {placement}")


def extract_tournament_slug(url_or_slug: str) -> str:
    """Extrai o slug do torneio a partir de uma URL do start.gg ou retorna o próprio slug."""
    value = url_or_slug.strip()
    if not value:
        raise ValueError("URL ou slug de torneio vazio.")

    if "start.gg" in value:
        normalized = value if "://" in value else f"https://{value}"
        parsed = urlparse(normalized)
        match = re.search(r"/tournament/([^/]+)", parsed.path)
        if not match:
            raise ValueError(f"Não foi possível extrair o slug da URL: {url_or_slug}")
        return match.group(1)

    slug = value.strip("/").removeprefix("tournament/").strip("/")
    if not slug:
        raise ValueError(f"Slug de torneio inválido: {url_or_slug}")
    return slug


def sanitize_sheet_title(name: str) -> str:
    """Remove caracteres problemáticos para nomes de abas e referências A1 no Sheets."""
    cleaned = re.sub(r"[:\\/?*]+", " - ", name)
    cleaned = re.sub(r"[\[\]]+", " ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" '")
    cleaned = re.sub(r"^-\s+|\s+-$", "", cleaned).strip()
    if not cleaned.strip("- "):
        return "Sem Nome"
    return cleaned[:100].rstrip()


def resolve_game_tab_title(game_name: str) -> str:
    """Resolve o título da aba de um jogo evitando colisão com a aba de histórico."""
    title = sanitize_sheet_title(game_name)
    if title == HISTORY_SHEET_NAME:
        return f"{HISTORY_SHEET_NAME} (Jogo)"[:100]
    return title


def parse_tournament_podiums(tournament: dict[str, Any]) -> list[PodiumEntry]:
    """Converte a resposta GraphQL de um torneio em registros de pódio."""
    entries: list[PodiumEntry] = []
    t_id = int(tournament["id"])
    t_name = tournament["name"]
    t_slug = tournament["slug"].removeprefix("tournament/")

    for event in tournament.get("events") or []:
        videogame = event.get("videogame") or {}
        game_name = videogame.get("name") or event.get("name") or "Desconhecido"
        standings = (event.get("standings") or {}).get("nodes") or []

        if not standings:
            print(f"[AVISO] Evento sem standings finalizados: {t_name} -> {game_name}")
            continue

        event_id = int(event["id"])
        for node in standings:
            placement = node.get("placement")
            if placement not in VALID_PLACEMENTS:
                continue

            entrant = node.get("entrant") or {}
            participants = entrant.get("participants") or []

            if not participants:
                fallback_name = (entrant.get("name") or "Desconhecido").strip()
                resolved_players = [(f"name:{fallback_name.lower()}", fallback_name)]
            else:
                resolved_players = []
                for participant in participants:
                    player = participant.get("player") or {}
                    gamer_tag = (
                        player.get("gamerTag")
                        or participant.get("gamerTag")
                        or entrant.get("name")
                        or "Desconhecido"
                    ).strip()
                    # Usa o player.id global para resistir a mudanças de nick/prefixo
                    player_id = (
                        str(player["id"])
                        if player.get("id")
                        else f"name:{gamer_tag.lower()}"
                    )
                    resolved_players.append((player_id, gamer_tag))

            for player_id, gamer_tag in resolved_players:
                entries.append(
                    PodiumEntry(
                        tournament_id=t_id,
                        tournament_slug=t_slug,
                        tournament_name=t_name,
                        event_id=event_id,
                        game_name=game_name,
                        placement=int(placement),
                        player_id=player_id,
                        gamer_tag=gamer_tag,
                    )
                )

    return entries


def fetch_tournament_podiums(
    slug: str, token: str, session: requests.Session | None = None
) -> list[PodiumEntry]:
    """Busca o Top 3 de cada evento do torneio via GraphQL API do start.gg."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    payload = {
        "query": TOURNAMENT_TOP3_QUERY,
        "variables": {"slug": slug},
    }

    requester = session.post if session is not None else requests.post
    response = requester(STARTGG_API_URL, json=payload, headers=headers, timeout=30)
    response.raise_for_status()
    data = response.json()

    if "errors" in data:
        raise RuntimeError(f"Erro GraphQL para '{slug}': {data['errors']}")

    tournament = data.get("data", {}).get("tournament")
    if not tournament:
        raise ValueError(f"Torneio não encontrado no start.gg: '{slug}'")

    return parse_tournament_podiums(tournament)


def build_game_rankings(entries: list[PodiumEntry]) -> dict[str, list[PlayerStats]]:
    """Agrupa o histórico por aba de jogo e calcula o ranking ordenado de cada jogo."""
    # Ordena por tournament_id e event_id crescentes para o gamerTag mais recente prevalecer
    ordered_entries = sorted(entries, key=lambda e: (e.tournament_id, e.event_id))
    by_tab: dict[str, dict[str, PlayerStats]] = defaultdict(dict)

    for entry in ordered_entries:
        tab_title = resolve_game_tab_title(entry.game_name)
        game_bucket = by_tab[tab_title]
        if entry.player_id not in game_bucket:
            game_bucket[entry.player_id] = PlayerStats(gamer_tag=entry.gamer_tag)

        player_stats = game_bucket[entry.player_id]
        player_stats.gamer_tag = entry.gamer_tag
        player_stats.record_placement(entry.placement)

    rankings: dict[str, list[PlayerStats]] = {}
    for tab_title, players_map in sorted(by_tab.items()):
        rankings[tab_title] = sorted(
            players_map.values(),
            key=lambda p: (-p.top1, -p.top2, -p.top3, p.gamer_tag.lower()),
        )
    return rankings


def format_ranking_rows(ranking: list[PlayerStats]) -> list[list[Any]]:
    """Formata o ranking de um jogo como linhas para escrita no Google Sheets."""
    rows: list[list[Any]] = [RANKING_HEADERS]
    for idx, stats in enumerate(ranking, start=1):
        rows.append(
            [
                idx,
                stats.gamer_tag,
                stats.top1,
                stats.top2,
                stats.top3,
                stats.total,
            ]
        )
    return rows


def load_worksheets(spreadsheet: gspread.Spreadsheet) -> dict[str, gspread.Worksheet]:
    """Carrega todas as abas existentes em um cache por título."""
    return {ws.title: ws for ws in spreadsheet.worksheets()}


def get_or_create_worksheet(
    spreadsheet: gspread.Spreadsheet,
    title: str,
    worksheets_cache: dict[str, gspread.Worksheet],
    rows: int = DEFAULT_WORKSHEET_ROWS,
    cols: int = 10,
) -> gspread.Worksheet:
    if title in worksheets_cache:
        return worksheets_cache[title]

    ws = spreadsheet.add_worksheet(title=title, rows=rows, cols=cols)
    worksheets_cache[title] = ws
    return ws


def write_worksheet_safely(ws: gspread.Worksheet, rows: list[list[Any]]) -> None:
    """Redimensiona se necessário, sobrescreve os dados e limpa apenas linhas excedentes."""
    needed_rows = max(1, len(rows))
    needed_cols = max((len(row) for row in rows), default=1)

    if ws.row_count < needed_rows or ws.col_count < needed_cols:
        ws.resize(
            rows=max(ws.row_count, needed_rows + 20),
            cols=max(ws.col_count, needed_cols),
        )

    ws.update(
        values=rows,
        range_name="A1",
        value_input_option=gspread.utils.ValueInputOption.raw,
    )

    if ws.row_count > needed_rows:
        end_cell = gspread.utils.rowcol_to_a1(ws.row_count, ws.col_count)
        ws.batch_clear([f"A{needed_rows + 1}:{end_cell}"])


def load_history(
    spreadsheet: gspread.Spreadsheet,
    worksheets_cache: dict[str, gspread.Worksheet],
) -> list[PodiumEntry]:
    ws = get_or_create_worksheet(
        spreadsheet,
        HISTORY_SHEET_NAME,
        worksheets_cache,
        rows=HISTORY_MIN_ROWS,
        cols=10,
    )
    raw_rows = ws.get_all_values()
    if len(raw_rows) <= 1:
        return []

    entries: list[PodiumEntry] = []
    for row_idx, row in enumerate(raw_rows[1:], start=2):
        if not any(cell.strip() for cell in row):
            continue
        entries.append(PodiumEntry.from_row(row, row_number=row_idx))
    return entries


def save_history(
    spreadsheet: gspread.Spreadsheet,
    entries: list[PodiumEntry],
    worksheets_cache: dict[str, gspread.Worksheet],
) -> None:
    ws = get_or_create_worksheet(
        spreadsheet,
        HISTORY_SHEET_NAME,
        worksheets_cache,
        rows=HISTORY_MIN_ROWS,
        cols=10,
    )
    sorted_entries = sorted(
        entries,
        key=lambda e: (
            e.tournament_id,
            e.game_name.lower(),
            e.placement,
            e.gamer_tag.lower(),
        ),
    )
    rows = [HISTORY_HEADERS] + [entry.to_row() for entry in sorted_entries]
    write_worksheet_safely(ws, rows)


def rebuild_game_tabs(
    spreadsheet: gspread.Spreadsheet,
    entries: list[PodiumEntry],
    worksheets_cache: dict[str, gspread.Worksheet],
) -> None:
    """Recalcula e atualiza uma aba por jogo a partir do histórico completo."""
    rankings = build_game_rankings(entries)
    for tab_title, ranking in rankings.items():
        rows = format_ranking_rows(ranking)
        ws = get_or_create_worksheet(
            spreadsheet,
            tab_title,
            worksheets_cache,
            rows=max(50, len(rows) + 10),
            cols=8,
        )
        write_worksheet_safely(ws, rows)
        print(f"[OK] Aba '{tab_title}' atualizada ({len(ranking)} jogadores).")


def connect_spreadsheet(creds_file: str, spreadsheet_id: str) -> gspread.Spreadsheet:
    creds = Credentials.from_service_account_file(creds_file, scopes=SCOPES)
    client = gspread.authorize(creds)
    return client.open_by_key(spreadsheet_id)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sincroniza Top 1/2/3 de torneios do start.gg com o Google Sheets."
    )
    parser.add_argument(
        "urls",
        nargs="*",
        help="Uma ou mais URLs (ou slugs) de torneios do start.gg.",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="Apenas recalcula as abas dos jogos a partir da aba _Historico.",
    )
    args = parser.parse_args()
    if not args.urls and not args.rebuild:
        parser.error("Informe ao menos uma URL ou use --rebuild.")
    return args


def load_config(require_startgg: bool) -> Config:
    load_dotenv()

    token = os.getenv("STARTGG_TOKEN")
    spreadsheet_id = os.getenv("SPREADSHEET_ID")
    creds_file = os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json")

    missing: list[str] = []
    if not spreadsheet_id:
        missing.append("SPREADSHEET_ID")
    if require_startgg and not token:
        missing.append("STARTGG_TOKEN")

    if missing:
        vars_str = " e ".join(missing)
        raise ValueError(f"Defina {vars_str} no arquivo .env.")

    return Config(
        spreadsheet_id=spreadsheet_id,
        creds_file=creds_file,
        startgg_token=token,
    )


def main() -> None:
    args = parse_args()

    try:
        config = load_config(require_startgg=bool(args.urls))
    except ValueError as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        sys.exit(1)

    spreadsheet = connect_spreadsheet(config.creds_file, config.spreadsheet_id)
    worksheets_cache = load_worksheets(spreadsheet)
    history = load_history(spreadsheet, worksheets_cache)

    updated = False
    seen_slugs: set[str] = set()
    failed_urls: list[tuple[str, str]] = []

    if args.urls:
        with requests.Session() as session:
            for raw_url in args.urls:
                try:
                    slug = extract_tournament_slug(raw_url)
                    if slug in seen_slugs:
                        print(f"[AVISO] Torneio '{slug}' duplicado na entrada. Pulando.")
                        continue
                    seen_slugs.add(slug)

                    print(f"Buscando dados de '{slug}'...")
                    new_entries = fetch_tournament_podiums(
                        slug,
                        config.startgg_token or "",
                        session=session,
                    )
                except (ValueError, RuntimeError, requests.RequestException) as exc:
                    print(
                        f"[ERRO] Falha ao processar '{raw_url}': {exc}",
                        file=sys.stderr,
                    )
                    failed_urls.append((raw_url, str(exc)))
                    continue

                if not new_entries:
                    print(f"[AVISO] Nenhum pódio encontrado para '{slug}'. Pulando.")
                    continue

                target_tournament_id = new_entries[0].tournament_id
                target_slug = new_entries[0].tournament_slug
                history = [
                    e for e in history if e.tournament_id != target_tournament_id
                ]
                history.extend(new_entries)
                updated = True
                print(
                    f"[OK] {len(new_entries)} registros de pódio carregados "
                    f"para '{target_slug}'."
                )

    if updated:
        save_history(spreadsheet, history, worksheets_cache)
        rebuild_game_tabs(spreadsheet, history, worksheets_cache)
        print("Sincronização concluída.")
    elif args.rebuild:
        rebuild_game_tabs(spreadsheet, history, worksheets_cache)
        print("Abas recalculadas a partir do histórico.")
    else:
        print("Nenhum dado novo foi salvo.")

    if failed_urls:
        print("\nURLs com erro:", file=sys.stderr)
        for url, reason in failed_urls:
            print(f" - {url}: {reason}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

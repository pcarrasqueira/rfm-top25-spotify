#!/usr/bin/env python3
"""
Scrapa o historial de musicas tocadas na Antena 3 (antena3.rtp.pt/ja-tocou/)
e adiciona as novas a uma playlist Spotify, mantendo um limite de 300 tracks
e sem duplicados. Corre hora a hora via GitHub Actions.

Entradas cujo titulo OU artista coincida com um programa da grelha EPG da Antena 3 sao
automaticamente ignoradas (ex: "Manhãs da 3", "Logo Se Vê", "Portugália", etc.)

Entradas sem artista sao ignoradas.

O histórico usa .ja-tocou e campos .song-start, .song-title e .song-author.
--probe valida apenas as fontes públicas, sem aceder ao Spotify.
A3_USE_WARP=1 seleciona apenas o transporte local de metadados; nunca o Spotify.
"""

import argparse
import os
import re
import sys
import time
import datetime
import unicodedata
import requests
from bs4 import BeautifulSoup
from zoneinfo import ZoneInfo
from spotify_client import (
    QuotaExceededError,
    RateLimitError,
    get_access_token,
    get_playlist_uris_cached,
    normalize_track_key,
    search_track_cached,
    spotify_request as spotify,
)

SPOTIFY_TOKEN_URL      = "https://accounts.spotify.com/api/token"
SPOTIFY_SEARCH_URL     = "https://api.spotify.com/v1/search"
SPOTIFY_PLAYLIST_ITEMS = "https://api.spotify.com/v1/playlists/{id}/items"
SPOTIFY_PLAYLIST_URL   = "https://api.spotify.com/v1/playlists/{id}"
ANTENA3_URL            = "https://antena3.rtp.pt/ja-tocou/"
EPG_URL                = "https://www.rtp.pt/EPG/json/rtp-channels-page/list-grid/radio/3/{date}"
PLAYLIST_LIMIT         = 300
WINDOW_HOURS           = 1
MAX_METADATA_BYTES     = 2_000_000
A3_LOCAL_WARP_PROXY    = "socks5h://127.0.0.1:40000"
TIME_RE                = re.compile(r"(?:[01]?\d|2[0-3]):[0-5]\d")


def write_summary(lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def normalize(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text.lower().strip())
    return "".join(c for c in nfkd if not unicodedata.combining(c))


class SourceError(RuntimeError):
    """Metadados indisponíveis ou não reconhecidos. Nunca equivalem a zero músicas."""


def source_response(label, url, *, timeout):
    """Only two public metadata routes; no redirects, retries, or proxy fallback."""
    epg_prefix = EPG_URL.partition("{date}")[0]
    if url != ANTENA3_URL and not re.fullmatch(re.escape(epg_prefix) + r"\d{2}-\d{2}-\d{4}", url):
        raise SourceError(f"{label}: fonte de metadados nao autorizada")
    warp = os.environ.get("A3_USE_WARP", "0")
    if warp not in ("0", "1"):
        raise SourceError("A3_USE_WARP deve ser 0 ou 1")
    transport = "WARP local" if warp == "1" else "direto"
    known_types = {"text/html", "application/xhtml+xml", "application/json", "text/json", "text/plain"}
    try:
        # A fresh session with no inherited proxy, netrc credentials, cookies or global changes.
        # Requests uses its normal User-Agent; no browser impersonation.
        with requests.Session() as session:
            session.trust_env = False
            if warp == "1":
                session.proxies["https"] = A3_LOCAL_WARP_PROXY
            with session.get(url, timeout=timeout, allow_redirects=False, stream=True) as response:
                mime = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
                print(f"  [{label}] HTTP {response.status_code}; tipo={mime if mime in known_types else 'outro'}; "
                      f"transporte={transport}")
                if response.status_code != 200:
                    raise SourceError(f"{label}: HTTP {response.status_code}")
                if mime not in known_types:
                    raise SourceError(f"{label}: tipo de resposta inesperado")
                chunks = []
                size = 0
                for chunk in response.iter_content(16384):
                    size += len(chunk)
                    if size > MAX_METADATA_BYTES:
                        raise SourceError(f"{label}: limite de metadados excedido")
                    chunks.append(chunk)
                response._content = b"".join(chunks)
                response._content_consumed = True
                print(f"  [{label}] bytes={size}")
                return response
    except requests.RequestException as exc:
        # Never log proxy endpoint details, headers, cookies, identifiers or raw exceptions.
        raise SourceError(f"{label}: erro de transporte ({type(exc).__name__})") from None


def html_kind(soup):
    """Classificar erros HTML conhecidos sem reproduzir conteúdo do servidor."""
    title = normalize(soup.title.get_text(" ", strip=True)) if soup.title else ""
    visible = normalize(soup.get_text(" ", strip=True))
    markup = str(soup).casefold()
    if any(hint in visible for hint in ("not available in your country", "not available in your region",
                                        "nao disponivel no seu pais", "restricoes geograficas")):
        return "pagina de restricao geografica"
    if any(hint in visible for hint in ("access denied", "acesso negado", "forbidden",
                                        "access to this page has been denied", "requested url was rejected",
                                        "you have been blocked", "request blocked", "acesso bloqueado")):
        return "pagina de acesso negado"
    if ("just a moment" in title or soup.select_one("#challenge-form")
            or any(hint in visible for hint in ("checking your browser", "verify you are human",
                                                "enable javascript", "ative o javascript", "bot verification",
                                                "verifying your browser", "making sure you're not a bot"))
            or any(hint in markup for hint in ("challenge-platform", "captcha-delivery.com",
                                               "_incapsula_resource", "awswaf", "/sgcaptcha/"))):
        return "pagina de verificacao do navegador"
    if "document.cookie" in markup and any(hint in markup for hint in ("location.reload", "location.href")):
        return "pagina intermedia com verificacao de cookie no navegador"
    if any(hint in visible for hint in ("temporarily unavailable", "temporariamente indisponivel",
                                        "service unavailable", "under maintenance", "em manutencao")):
        return "pagina de indisponibilidade"
    scripts = len(soup.find_all("script"))
    forms = len(soup.find_all("form"))
    # Só estrutura e contagens, nunca o título, texto, scripts ou nomes dos cookies.
    return (f"HTML inesperado: titulo={bool(title)}, texto_visivel={len(visible)}, "
            f"scripts={scripts}, formularios={forms}")


def get_epg_program_names(lisbon_date: datetime.date) -> set[str]:
    date_str = lisbon_date.strftime("%d-%m-%Y")
    resp = source_response("EPG", EPG_URL.format(date=date_str), timeout=15)
    try:
        data = resp.json()
    except ValueError:
        kind = (html_kind(BeautifulSoup(resp.content, "lxml"))
                if resp.content.lstrip().startswith(b"<") else "JSON invalido")
        raise SourceError(f"EPG: {kind}; sem grelha verificavel") from None

    result = data.get("result") if isinstance(data, dict) else None
    if not isinstance(result, dict):
        raise SourceError("EPG: estrutura result invalida")
    names = set()
    for period in result.values():
        if not isinstance(period, list):
            raise SourceError("EPG: estrutura dos periodos invalida")
        for entry in period:
            if not isinstance(entry, dict):
                raise SourceError("EPG: estrutura de programa invalida")
            subs = entry.get("sub_program", [])
            if not isinstance(subs, list):
                raise SourceError("EPG: estrutura de subprogramas invalida")
            for item in (entry, *subs):
                if not isinstance(item, dict):
                    raise SourceError("EPG: estrutura de subprograma invalida")
                name = item.get("name")
                if isinstance(name, str) and name.strip():
                    names.add(normalize(name))
    if not names:
        raise SourceError("EPG: grelha sem nomes de programas verificaveis")
    print(f"  [EPG] {len(names)} programas carregados para {date_str}")
    return names


def get_history_rows():
    resp = source_response("Historico", ANTENA3_URL, timeout=20)
    # Prefer the station's explicit field names to row counts, styling or token positions.
    soup = BeautifulSoup(resp.content, "lxml", from_encoding=resp.encoding)
    lists = [ul for ul in soup.select(".ja-tocou ul") if ul.select_one(".song-start")]
    rows = lists[0].find_all("li", recursive=False) if len(lists) == 1 else []
    print(f"  [Historico] listas candidatas={len(lists)}; linhas={len(rows)}")
    if not rows:
        raise SourceError(f"Historico: lista de emissoes ausente ou nao reconhecida ({html_kind(soup)})")
    parsed = []
    for row in rows:
        time_node = row.select_one(".song-start")
        clock = time_node.get_text(" ", strip=True) if time_node else ""
        title_node = row.select_one(".song-title")
        artist_node = row.select_one(".song-author")
        title = title_node.get_text(" ", strip=True) if title_node else ""
        if not TIME_RE.fullmatch(clock) or not title:
            raise SourceError("Historico: linha com hora ou titulo invalido")
        artist = artist_node.get_text(" ", strip=True) if artist_node else ""
        parsed.append((clock, title, artist))
    if not any(row.select_one(".song-author") is not None for row in rows):
        raise SourceError("Historico: campo de artista nao reconhecido")
    return parsed


def fetch_tracks() -> list[dict]:
    lisbon_now = datetime.datetime.now(ZoneInfo("Europe/Lisbon")).replace(tzinfo=None)
    cutoff = lisbon_now - datetime.timedelta(hours=WINDOW_HOURS)
    print(f"  Janela: {cutoff:%H:%M} - {lisbon_now:%H:%M} Lisboa")

    # Stop on the first failure, including browser verification, and leave Spotify untouched.
    rows = get_history_rows()
    programs_by_date = {
        date: get_epg_program_names(date)
        for date in sorted({cutoff.date(), lisbon_now.date()})
    }

    tracks = []
    seen = set()
    skipped_epg = skipped_no_artist = in_window = 0
    for clock, title, artist in rows:
        h, m = map(int, clock.split(":"))
        rec_dt = lisbon_now.replace(hour=h, minute=m, second=0, microsecond=0)
        if rec_dt > lisbon_now:
            rec_dt -= datetime.timedelta(days=1)
        if rec_dt < cutoff:
            continue
        in_window += 1
        if not artist:
            skipped_no_artist += 1
            continue
        programs = programs_by_date[rec_dt.date()]
        if normalize(title) in programs or normalize(artist) in programs:
            skipped_epg += 1
            continue
        key = (title.upper(), artist.upper())
        if key not in seen:
            seen.add(key)
            tracks.append({"artist": artist, "title": title})
    print(f"  [Historico] linhas validas={len(rows)}; na janela={in_window}; "
          f"sem artista={skipped_no_artist}; programas={skipped_epg}; candidatos={len(tracks)}")
    return tracks


def search_track(token: str, artist: str, title: str) -> dict | None:
    return search_track_cached(
        token,
        artist,
        title,
        queries=[f'track:"{title}" artist:"{artist}"', f"{artist} {title}"],
        limit=5,
        request_fn=spotify,
    )


def get_playlist_uris(
    token: str, playlist_id: str
) -> tuple[list[str], dict[tuple[str, str], dict[str, str]]]:
    return get_playlist_uris_cached(
        token,
        playlist_id,
        playlist_items_url=SPOTIFY_PLAYLIST_ITEMS,
        playlist_url=SPOTIFY_PLAYLIST_URL,
        request_fn=spotify,
    )


def remove_items(token: str, playlist_id: str, uris: list[str]) -> None:
    url = SPOTIFY_PLAYLIST_ITEMS.format(id=playlist_id)
    for i in range(0, len(uris), 100):
        spotify("DELETE", url, token, json={"items": [{"uri": u} for u in uris[i:i + 100]]})


def add_items(token: str, playlist_id: str, uris: list[str]) -> None:
    url = SPOTIFY_PLAYLIST_ITEMS.format(id=playlist_id)
    for i in range(0, len(uris), 100):
        spotify("POST", url, token, json={"uris": uris[i:i + 100], "position": i})
        time.sleep(0.2)


def trim_playlist(token: str, playlist_id: str, current_uris: list[str]) -> tuple[list[str], int]:
    target  = PLAYLIST_LIMIT
    removed = 0
    if len(current_uris) > target:
        overflow     = len(current_uris) - target
        to_remove    = current_uris[-overflow:]
        removed      = len(to_remove)
        print(f"  A remover {removed} tracks antigos...")
        remove_items(token, playlist_id, to_remove)
        current_uris = current_uris[:-overflow]
    return current_uris, removed


def update_playlist_description(token: str, playlist_id: str, description: str) -> None:
    url = SPOTIFY_PLAYLIST_URL.format(id=playlist_id)
    spotify("PUT", url, token, json={"description": description})


def main() -> None:
    print("=== Antena 3 Live -> Spotify ===")

    print("\nA recolher tracks da Antena 3...")
    raw_tracks = fetch_tracks()
    if not raw_tracks:
        print("Nenhum track encontrado na janela de tempo, a sair.")
        write_summary(["## Antena 3 Live -> Spotify", "", "Sem tracks novos na ultima 1h."])
        sys.exit(0)

    print("\nA autenticar no Spotify...")
    token       = get_access_token()
    playlist_id = os.environ["SPOTIFY_ANTENA3_LIVE_PLAYLIST_ID"]

    print("\nA ler playlist actual...")
    current_uris, playlist_lookup = get_playlist_uris(token, playlist_id)
    current_set  = set(current_uris)
    print(f"  {len(current_uris)} tracks na playlist")

    print(f"\nA pesquisar {len(raw_tracks)} tracks no Spotify...")
    results  = []
    new_uris = []
    try:
        for t in raw_tracks:
            match = playlist_lookup.get(normalize_track_key(t["artist"], t["title"]))
            if match:
                results.append({"track": t, "status": "skipped", "match": match})
                print(f"  ~ {t['artist']} - {t['title']} (ja existe; cache da playlist)")
                continue

            match = search_track(token, t["artist"], t["title"])
            if not match:
                results.append({"track": t, "status": "not_found"})
                print(f"  \u2717 {t['artist']} - {t['title']}")
            elif match["uri"] in current_set:
                results.append({"track": t, "status": "skipped", "match": match})
                print(f"  ~ {t['artist']} - {t['title']} (ja existe)")
            else:
                results.append({"track": t, "status": "added", "match": match})
                new_uris.append(match["uri"])
                current_set.add(match["uri"])
                print(f"  \u2713 {t['artist']} - {t['title']}")
    except QuotaExceededError as e:
        msg = f"Spotify quota excedida; run adiada — {e}"
        print(f"\n  {msg}")
        write_summary(["## Antena 3 Live -> Spotify", "", f"> ⚠️ {msg}"])
        sys.exit(0)
    except RateLimitError as e:
        msg = f"\u23f3 Rate limit atingido \u2014 Spotify pede para aguardar **{e.retry_after}s** antes de tentar de novo."
        print(f"\n  {msg}")
        write_summary(["## Antena 3 Live -> Spotify", "", f"> \u26a0\ufe0f {msg}"])
        sys.exit(1)

    added     = [r for r in results if r["status"] == "added"]
    skipped   = [r for r in results if r["status"] == "skipped"]
    not_found = [r for r in results if r["status"] == "not_found"]
    print(f"\nNovos: {len(added)} | Ja na playlist: {len(skipped)} | Nao encontrados: {len(not_found)}")

    if new_uris:
        print(f"  A adicionar {len(new_uris)} tracks...")
        add_items(token, playlist_id, new_uris)
        current_uris = new_uris + current_uris
        print("Playlist actualizada!")
    else:
        print("Nenhum track novo para adicionar.")

    # Only remove old songs after every addition has been confirmed.
    # Also finish trimming a previous run that stopped after a successful add.
    current_uris, removed_count = trim_playlist(token, playlist_id, current_uris)

    if new_uris:
        lisbon_str = datetime.datetime.now(ZoneInfo("Europe/Lisbon")).strftime("%d/%m/%Y %H:%M")
        update_playlist_description(token, playlist_id, f"Actualizado a {lisbon_str}")
    else:
        print("Sem alterações na playlist; descrição não atualizada.")

    now          = datetime.datetime.now(datetime.UTC).strftime("%d/%m/%Y %H:%M UTC")
    playlist_url = f"https://open.spotify.com/playlist/{playlist_id}"

    summary = [
        "## Antena 3 Live -> Spotify",
        f"> Actualizado em **{now}** &nbsp;\u2014&nbsp; [Abrir playlist]({playlist_url})",
        "",
        f"**{len(added)}/{len(raw_tracks)} tracks** adicionados &nbsp;|&nbsp; {len(skipped)} ja existentes &nbsp;|&nbsp; {len(not_found)} nao encontrados",
        "",
        "| Artista (r\u00e1dio) | M\u00fasica (r\u00e1dio) | Artista (Spotify) | M\u00fasica (Spotify) | Estado |",
        "|---|---|---|---|---|",
    ]
    for r in results:
        t  = r["track"]
        m  = r.get("match") or {}
        sp_artist = m.get("spotify_artist", "")
        sp_title  = m.get("spotify_title", "")
        if r["status"] == "added":
            estado = "\u2705 adicionado"
        elif r["status"] == "skipped":
            estado = "\u23ed\ufe0f j\u00e1 existe"
        else:
            estado = "\u274c n\u00e3o encontrado"
        summary.append(f"| {t['artist']} | {t['title']} | {sp_artist} | {sp_title} | {estado} |")

    if removed_count:
        summary += ["", f"_{removed_count} tracks antigos removidos para manter limite de {PLAYLIST_LIMIT}._"]

    write_summary(summary)


def cli(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", action="store_true", help="Validar só os metadados da RTP, sem Spotify.")
    args = parser.parse_args(argv)
    try:
        if args.probe:
            tracks = fetch_tracks()
            print(f"Diagnostico concluido: {len(tracks)} candidatos; Spotify nao contactado.")
        else:
            main()
    except SourceError as exc:
        print(f"Erro na fonte RTP: {exc}", file=sys.stderr)
        write_summary(["## Antena 3: falha na fonte RTP", "", str(exc), "", "Spotify nao contactado."])
        return 1
    except QuotaExceededError as exc:
        message = f"Spotify quota excedida; run adiada — {exc}"
        print(f"\n  {message}")
        write_summary(["## Antena 3 Live -> Spotify", "", f"> ⚠️ {message}"])
        sys.exit(0)
    except RateLimitError as exc:
        message = f"Rate limit Spotify — aguardar aproximadamente {exc.retry_after}s."
        print(f"\n  {message}")
        write_summary(["## Antena 3 Live -> Spotify", "", f"> ⚠️ {message}"])
        sys.exit(1)


if __name__ == "__main__":
    sys.exit(cli())

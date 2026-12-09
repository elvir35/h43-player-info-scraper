from __future__ import annotations

import argparse
import json
import re
import tempfile
import unicodedata
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup, Tag

CLUB_NAME = "H43 Lund"
SPORTADMIN_SUFFIX_PLAYERS = "_1"
SPORTADMIN_SUFFIX_COACHES = "_2"
MIN_PLAYERS = 1
MIN_COACHES = 1
MAX_COUNT_REDUCTION_RATIO = 0.35
USER_AGENT = (
    "h43-lund-player-scraper/0.1 "
    "(public SportAdmin page scraper; contact via repository issues)"
)
DETAIL_LABELS = {"Nummer", "Position", "Roll", "Ålder", "Moderklubb", "Smeknamn"}
PROFIXIO_PHOTO_ALT_PREFIX = "Player photo of "
PROFIXIO_CACHE_PATH = Path("data/profixio_roster.json")
PROFIXIO_POSITION_CODES = {"MV", "V6", "V9", "M6", "M9", "H6", "H9"}
PROFIXIO_NAME_ALIASES = {
    "men": {"gustav mölhede": "gustav andreasson mölhede"},
    "ladies": {
        "alice pyka": "alice albertsson pyka",
        "ellinor leijon": "ellinor lejon",
        "florencia pérez skogsborg": "florencia perez skogsborg",
        "hanna ohlsson": "hanna olsson",
        "selma heinonen - persson": "selma heinonen-persson",
    },
}


@dataclass(frozen=True)
class SquadConfig:
    key: str
    team_name: str
    group_id: str
    source_url: str
    output_path: Path
    profixio_url: str | None = None


MEN_SQUAD = SquadConfig(
    key="men",
    team_name="Herrar A",
    group_id="125511",
    source_url="https://h43lund.web.sportadmin.se/grupp/?ID=125511",
    output_path=Path("data/players.json"),
    profixio_url="https://www.profixio.com/app/lx/competition/leagueid28141/teams/1570930?k=1182233&t=players",
)
LADIES_SQUAD = SquadConfig(
    key="ladies",
    team_name="Damer A",
    group_id="147067",
    source_url="https://h43lund.web.sportadmin.se/grupp/?ID=147067",
    output_path=Path("data/ladies_players.json"),
    profixio_url="https://www.profixio.com/app/lx/competition/leagueid28093/teams/1576009?k=1182404&t=players",
)
SQUADS = {squad.key: squad for squad in (MEN_SQUAD, LADIES_SQUAD)}
SOURCE_URL = MEN_SQUAD.source_url


class ScraperError(RuntimeError):
    """Raised when the public SportAdmin page cannot be safely scraped."""


@dataclass(frozen=True)
class Player:
    name: str
    number: str
    position: str | None
    age: int | None
    image_url: str | None
    profile_url: str | None

    def as_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "number": self.number,
            "position": self.position,
            "age": self.age,
            "image_url": self.image_url,
            "profile_url": self.profile_url,
        }


@dataclass(frozen=True)
class Coach:
    name: str
    role: str | None
    age: int | None
    image_url: str | None
    profile_url: str | None

    def as_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "role": self.role,
            "age": self.age,
            "image_url": self.image_url,
            "profile_url": self.profile_url,
        }


def fetch_html(
    url: str = SOURCE_URL, timeout: int = 30, *, user_agent: str | None = USER_AGENT
) -> str:
    headers = {"Accept": "text/html,application/xhtml+xml"}
    if user_agent:
        headers["User-Agent"] = user_agent
    response = requests.get(url, timeout=timeout, headers=headers)
    if not response.ok:
        raise ScraperError(f"Request to {url} failed with HTTP {response.status_code}")
    response.encoding = response.apparent_encoding or response.encoding
    return response.text


def parse_players(
    html: str,
    source_url: str = SOURCE_URL,
    squad: SquadConfig = MEN_SQUAD,
) -> list[Player]:
    soup = BeautifulSoup(html, "html.parser")
    assert_expected_page(soup, squad)

    players: list[Player] = []
    for row in soup.select("div.userRow[onclick]"):
        detail_id = _detail_id_from_onclick(row.get("onclick", ""))
        if not detail_id or not detail_id.endswith(SPORTADMIN_SUFFIX_PLAYERS):
            continue

        detail = soup.find(id=detail_id)
        if not isinstance(detail, Tag):
            continue

        visible = _visible_row_fields(row, source_url)
        details = _detail_fields(detail)
        number = _normalize_number(details.get("Nummer") or "")
        name = _normalize_name(visible.get("name", ""), number)
        position = _clean_text(details.get("Position") or visible.get("position") or "")
        age = _parse_age(details.get("Ålder") or visible.get("age") or "")
        image_url = _best_image_url(detail, row, source_url)

        if not name:
            raise ScraperError(f"Found player row without a name in detail block {detail_id}")

        players.append(
            Player(
                name=name,
                number=number or "-",
                position=position or None,
                age=age,
                image_url=image_url,
                profile_url=_profile_url(row, source_url),
            )
        )

    players = _dedupe_players(players)
    if len(players) < MIN_PLAYERS:
        raise ScraperError("No public player entries were found on the SportAdmin page")
    return players


def parse_coaches(
    html: str,
    source_url: str = SOURCE_URL,
    squad: SquadConfig = MEN_SQUAD,
) -> list[Coach]:
    soup = BeautifulSoup(html, "html.parser")
    assert_expected_page(soup, squad)

    coaches: list[Coach] = []
    for row in soup.select("div.userRow[onclick]"):
        detail_id = _detail_id_from_onclick(row.get("onclick", ""))
        if not detail_id or not detail_id.endswith(SPORTADMIN_SUFFIX_COACHES):
            continue

        detail = soup.find(id=detail_id)
        if not isinstance(detail, Tag):
            continue

        visible = _visible_row_fields(row, source_url)
        details = _detail_fields(detail)
        name = _normalize_name(visible.get("name", ""), details.get("Nummer"))
        role = _clean_text(details.get("Roll") or visible.get("position") or "")
        age = _parse_age(details.get("Ålder") or visible.get("age") or "")
        image_url = _best_image_url(detail, row, source_url)

        if not name:
            raise ScraperError(f"Found coach row without a name in detail block {detail_id}")

        coaches.append(
            Coach(
                name=name,
                role=role or None,
                age=age,
                image_url=image_url,
                profile_url=_profile_url(row, source_url),
            )
        )

    coaches = _dedupe_coaches(coaches)
    if len(coaches) < MIN_COACHES:
        raise ScraperError("No public coach/leader entries were found on the SportAdmin page")
    return coaches


def parse_squad(
    html: str,
    source_url: str = SOURCE_URL,
    squad: SquadConfig = MEN_SQUAD,
) -> tuple[list[Player], list[Coach]]:
    soup = BeautifulSoup(html, "html.parser")
    assert_expected_page(soup, squad)
    return _parse_players_from_soup(soup, source_url), _parse_coaches_from_soup(soup, source_url)


def _parse_players_from_soup(soup: BeautifulSoup, source_url: str) -> list[Player]:
    players = [
        Player(name, _normalize_number(fields.get("Nummer", "")) or "-",
               fields.get("Position"), _parse_age(fields.get("Ålder", "")), photo, None)
        for name, fields, photo in _modern_members(soup, source_url, {"Spelare"})
    ]
    for row in soup.select("div.userRow[onclick]"):
        detail_id = _detail_id_from_onclick(row.get("onclick", ""))
        if not detail_id or not detail_id.endswith(SPORTADMIN_SUFFIX_PLAYERS):
            continue

        detail = soup.find(id=detail_id)
        if not isinstance(detail, Tag):
            continue

        visible = _visible_row_fields(row, source_url)
        details = _detail_fields(detail)
        number = _normalize_number(details.get("Nummer") or "")
        name = _normalize_name(visible.get("name", ""), number)
        position = _clean_text(details.get("Position") or visible.get("position") or "")
        age = _parse_age(details.get("Ålder") or visible.get("age") or "")
        image_url = _best_image_url(detail, row, source_url)

        if not name:
            raise ScraperError(f"Found player row without a name in detail block {detail_id}")

        players.append(
            Player(
                name=name,
                number=number or "-",
                position=position or None,
                age=age,
                image_url=image_url,
                profile_url=_profile_url(row, source_url),
            )
        )

    players = _dedupe_players(players)
    if len(players) < MIN_PLAYERS:
        raise ScraperError("No public player entries were found on the SportAdmin page")
    return players


def _parse_coaches_from_soup(soup: BeautifulSoup, source_url: str) -> list[Coach]:
    coaches = [
        Coach(name, fields.get("Roll"), _parse_age(fields.get("Ålder", "")), photo, None)
        for name, fields, photo in _modern_members(
            soup, source_url, {"Ledare", "Tränarstab", "Tr�narstab"}
        )
    ]
    for row in soup.select("div.userRow[onclick]"):
        detail_id = _detail_id_from_onclick(row.get("onclick", ""))
        if not detail_id or not detail_id.endswith(SPORTADMIN_SUFFIX_COACHES):
            continue

        detail = soup.find(id=detail_id)
        if not isinstance(detail, Tag):
            continue

        visible = _visible_row_fields(row, source_url)
        details = _detail_fields(detail)
        name = _normalize_name(visible.get("name", ""), details.get("Nummer"))
        role = _clean_text(details.get("Roll") or visible.get("position") or "")
        age = _parse_age(details.get("Ålder") or visible.get("age") or "")
        image_url = _best_image_url(detail, row, source_url)

        if not name:
            raise ScraperError(f"Found coach row without a name in detail block {detail_id}")

        coaches.append(
            Coach(
                name=name,
                role=role or None,
                age=age,
                image_url=image_url,
                profile_url=_profile_url(row, source_url),
            )
        )

    coaches = _dedupe_coaches(coaches)
    if len(coaches) < MIN_COACHES:
        raise ScraperError("No public coach/leader entries were found on the SportAdmin page")
    return coaches


def _modern_members(soup: BeautifulSoup, source_url: str, headings: set[str]):
    for member in soup.select("details.sa-team__member"):
        item = member.find_parent("li")
        header = item.find_previous_sibling("li", class_="sa-team__list-header") if item else None
        section = header.get_text(strip=True) if header else "Spelare"
        if section not in headings:
            continue
        name_tag = member.select_one("summary .sa-team__member-name")
        name = _clean_text(name_tag.get_text(" ", strip=True)) if name_tag else ""
        if not name:
            raise ScraperError("Found a public roster card without a name")
        fields = {}
        for label in member.select("dl dt"):
            value = label.find_next_sibling()
            if value and value.name == "dd":
                key = label.get_text(strip=True).replace("\ufffdlder", "Ålder")
                fields[key] = value.get_text(" ", strip=True)
        photo = _best_image_url(member.select_one(".sa-team__member-detail-body") or member,
                                member.select_one("summary") or member, source_url)
        yield name, fields, photo


def build_document(
    players: list[Player],
    coaches: list[Coach] | None = None,
    squad: SquadConfig = MEN_SQUAD,
) -> dict[str, Any]:
    return {
        "schema_version": 3,
        "group": {
            "club": CLUB_NAME,
            "team": squad.team_name,
            "sportadmin_group_id": squad.group_id,
            "source_url": squad.source_url,
        },
        "players": [player.as_json() for player in players],
        "coaches": [coach.as_json() for coach in coaches or []],
    }


def validate_document(
    document: dict[str, Any],
    previous: dict[str, Any] | None = None,
    squad: SquadConfig = MEN_SQUAD,
) -> None:
    if document.get("schema_version") != 3:
        raise ScraperError("players.json schema_version must be 3")

    group = document.get("group")
    if not isinstance(group, dict):
        raise ScraperError("players.json must contain group metadata")
    if group.get("source_url") != squad.source_url or group.get("sportadmin_group_id") != squad.group_id:
        raise ScraperError("players.json does not describe the expected H43 Lund SportAdmin group")
    if group.get("team") != squad.team_name:
        raise ScraperError(f"players.json does not describe the expected {squad.team_name} squad")

    players = document.get("players")
    if not isinstance(players, list) or not players:
        raise ScraperError("players.json must contain at least one player")

    coaches = document.get("coaches")
    if not isinstance(coaches, list) or not coaches:
        raise ScraperError("players.json must contain at least one coach")

    _validate_people(players, "Player", "position")
    _validate_people(coaches, "Coach", "role")

    if previous:
        _validate_count_drop(previous, "players", players, "Player")
        _validate_count_drop(previous, "coaches", coaches, "Coach")


def _validate_people(people: list[Any], label: str, role_key: str) -> None:
    seen: set[tuple[Any, ...]] = set()
    for index, person in enumerate(people):
        if not isinstance(person, dict):
            raise ScraperError(f"{label} #{index + 1} must be an object")
        if not _clean_text(str(person.get("name") or "")):
            raise ScraperError(f"{label} #{index + 1} is missing a name")
        key = (
            _identity_text(str(person.get("name") or "")),
            person.get("number"),
            person.get(role_key),
            person.get("age"),
        )
        if key in seen:
            raise ScraperError(f"Duplicate {label.lower()} remains after normalization: {person.get('name')}")
        seen.add(key)


def _validate_count_drop(previous: dict[str, Any], key: str, current: list[Any], label: str) -> None:
    if isinstance(previous.get(key), list):
        previous_count = len(previous[key])
        current_count = len(current)
        if previous_count > 0 and current_count < previous_count * (1 - MAX_COUNT_REDUCTION_RATIO):
            raise ScraperError(
                f"{label} count dropped suspiciously: "
                f"{previous_count} previously, {current_count} now"
            )


def scrape_to_file(
    output_path: Path,
    source_url: str | None = None,
    squad: SquadConfig = MEN_SQUAD,
) -> dict[str, Any]:
    source_url = source_url or squad.source_url
    html = fetch_html(source_url)
    players, coaches = parse_squad(html, source_url, squad)
    if squad.profixio_url:
        cache = _read_json_if_exists(PROFIXIO_CACHE_PATH)
        if cache is None or squad.key not in cache:
            raise ScraperError(f"Missing {squad.key} data in {PROFIXIO_CACHE_PATH}")
        defaults = cache[squad.key]
        aliases = PROFIXIO_NAME_ALIASES.get(squad.key, {})
        players = _fill_roster_photos(players, defaults["player_photos"], aliases)
        players = _fill_player_positions(players, defaults["positions"], aliases)
        coaches = _fill_roster_photos(coaches, defaults["coach_photos"])
    document = build_document(players, coaches, squad)
    previous = _read_json_if_exists(output_path)
    validate_document(document, previous, squad)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(document, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    return document


def _needs_photo(person: Player | Coach) -> bool:
    return not person.image_url or urlsplit(person.image_url).path.endswith("/buddy.png")


def _needs_position(player: Player) -> bool:
    return not _clean_text(player.position or "").strip("-–— ")


def _profixio_name_key(name: str) -> str:
    return _identity_text(unicodedata.normalize("NFC", name))


def _fetch_profixio_roster(profixio_url: str) -> BeautifulSoup:
    try:
        # Profixio rejects the SportAdmin-specific user agent.
        html = fetch_html(profixio_url, user_agent=None)
    except requests.RequestException as error:
        raise ScraperError(f"Could not fetch Profixio roster from {profixio_url}: {error}") from error
    soup = BeautifulSoup(html, "html.parser")
    if not soup.select_one(r'div[wire\:key^="playercard"]'):
        raise ScraperError(f"No Profixio player cards found at {profixio_url}")
    return soup


RosterMember = TypeVar("RosterMember", Player, Coach)


def _profixio_photos(soup: BeautifulSoup, profixio_url: str, card_prefix: str) -> dict[str, str]:
    selector = f'div[wire\\:key^="{card_prefix}"] img[src][alt^="{PROFIXIO_PHOTO_ALT_PREFIX}"]'
    photos_by_name: dict[str, set[str]] = {}
    for image in soup.select(selector):
        name = _profixio_name_key(image["alt"].removeprefix(PROFIXIO_PHOTO_ALT_PREFIX))
        src = image["src"].strip()
        if name and src:
            photo_url = urljoin(profixio_url, src)
            if urlsplit(photo_url).scheme in {"http", "https"}:
                photos_by_name.setdefault(name, set()).add(photo_url)

    return {name: next(iter(urls)) for name, urls in photos_by_name.items() if len(urls) == 1}


def _fill_roster_photos(
    people: list[RosterMember],
    photos_by_name: dict[str, str],
    aliases: dict[str, str] | None = None,
) -> list[RosterMember]:
    aliases = aliases or {}
    updated_people = []
    for person in people:
        name = _profixio_name_key(person.name)
        photo = photos_by_name.get(aliases.get(name, name))
        if _needs_photo(person) and photo:
            person = replace(person, image_url=photo)
        updated_people.append(person)
    return updated_people


def _profixio_positions(soup: BeautifulSoup) -> dict[str, str]:
    positions_by_name: dict[str, set[str]] = {}
    for card in soup.select(r'div[wire\:key^="playercard"]'):
        photo = card.select_one(f'img[alt^="{PROFIXIO_PHOTO_ALT_PREFIX}"]')
        if photo:
            name = photo["alt"].removeprefix(PROFIXIO_PHOTO_ALT_PREFIX)
        else:
            name = " ".join(
                link.get_text(" ", strip=True) for link in card.select('a.truncate[href*="/player/"]')
            )
        key = _profixio_name_key(name)
        if key:
            codes = PROFIXIO_POSITION_CODES.intersection(
                span.get_text(strip=True) for span in card.select("span.font-semibold")
            )
            positions_by_name.setdefault(key, set()).update(codes)

    return {name: next(iter(codes)) for name, codes in positions_by_name.items() if len(codes) == 1}


def _fill_player_positions(
    players: list[Player], positions_by_name: dict[str, str], aliases: dict[str, str]
) -> list[Player]:
    updated_players = []
    for player in players:
        name = _profixio_name_key(player.name)
        position = positions_by_name.get(aliases.get(name, name))
        if _needs_position(player) and position:
            player = replace(player, position=position)
        updated_players.append(player)
    return updated_players


def _refresh_profixio_cache(squads: list[SquadConfig]) -> None:
    cache = _read_json_if_exists(PROFIXIO_CACHE_PATH) or {}
    for squad in squads:
        url = squad.profixio_url
        if not url:
            raise ScraperError(f"No Profixio roster configured for {squad.team_name}")
        soup = _fetch_profixio_roster(url)
        player_photos = _profixio_photos(soup, url, "playercard")
        if not player_photos:
            raise ScraperError(f"No usable Profixio player photos found for {squad.team_name}")
        cache[squad.key] = {
            "player_photos": player_photos,
            "coach_photos": _profixio_photos(soup, url, "leadercard"),
            "positions": _profixio_positions(soup),
        }

    PROFIXIO_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=PROFIXIO_CACHE_PATH.parent, delete=False
    ) as handle:
        temporary_path = Path(handle.name)
    try:
        temporary_path.write_text(
            json.dumps(cache, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        temporary_path.replace(PROFIXIO_CACHE_PATH)
    finally:
        temporary_path.unlink(missing_ok=True)


def assert_expected_page(soup: BeautifulSoup, squad: SquadConfig = MEN_SQUAD) -> None:
    title = _clean_text(soup.title.get_text(" ", strip=True) if soup.title else "")
    page_text = _clean_text(soup.get_text(" ", strip=True))
    if "SportAdmin" not in page_text and not soup.select_one("div.userRow[onclick]"):
        raise ScraperError("The response does not look like a SportAdmin public page")
    if CLUB_NAME not in page_text or "Truppen" not in page_text or "Spelare" not in page_text:
        raise ScraperError("The expected H43 Lund squad page markers were not found")
    if squad.team_name.upper() not in title.upper() and squad.team_name not in page_text:
        raise ScraperError(f"The expected H43 Lund {squad.team_name} group was not detected")


def _visible_row_fields(row: Tag, source_url: str) -> dict[str, str | None]:
    name_link = row.select_one("td a")
    image = row.select_one("img[src]")
    spans = [_clean_text(span.get_text(" ", strip=True)) for span in row.select("span")]
    return {
        "name": _clean_text(name_link.get_text(" ", strip=True)) if name_link else "",
        "position": spans[0].replace("\xa0", " ").strip() if spans else "",
        "age": next((span for span in spans if "år" in span), ""),
        "image_url": urljoin(source_url, image.get("src", "")) if image else None,
    }


def _detail_fields(detail: Tag) -> dict[str, str]:
    fields: dict[str, str] = {}
    for row in detail.select("tr.borderBtm"):
        parts = [_clean_text(part) for part in row.get_text("\n", strip=True).split("\n")]
        parts = [part for part in parts if part]
        index = 0
        while index < len(parts):
            label = parts[index]
            if label not in DETAIL_LABELS:
                index += 1
                continue

            value_parts: list[str] = []
            index += 1
            while index < len(parts) and parts[index] not in DETAIL_LABELS:
                value_parts.append(parts[index])
                index += 1

            value = _clean_text(" ".join(value_parts))
            if value:
                fields[label] = value
    return fields


def _detail_id_from_onclick(onclick: str) -> str | None:
    match = re.search(r"#(userInfo[0-9]+_[0-9]+)", onclick)
    return match.group(1) if match else None


def _best_image_url(detail: Tag, row: Tag, source_url: str) -> str | None:
    detail_image = detail.select_one("img[src]")
    row_image = row.select_one("img[src]")
    src = ""
    if detail_image:
        src = detail_image.get("src", "")
    if (not src or "buddy.png" in src) and row_image:
        src = row_image.get("src", "")
    return urljoin(source_url, src) if src else None


def _profile_url(row: Tag, source_url: str) -> str | None:
    link = row.select_one("a[href]")
    if not link:
        return None
    href = _clean_text(link.get("href", ""))
    if not href or href.startswith("javascript:") or href == "#":
        return None
    return urljoin(source_url, href)


def _normalize_name(raw_name: str, number: str | None = None) -> str:
    name = _clean_text(raw_name)
    if number:
        number_pattern = re.escape(_normalize_number(number))
        name = re.sub(rf"^#?{number_pattern}\s*", "", name)
    name = re.sub(r"^#\d+\s+", "", name)
    return _clean_text(name)


def _normalize_number(raw_number: str) -> str:
    match = re.search(r"#?\s*(\d+)", raw_number or "")
    return match.group(1) if match else ""


def _parse_age(raw_age: str) -> int | None:
    match = re.search(r"\d+", raw_age or "")
    return int(match.group(0)) if match else None


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value.replace("\xa0", " ")).strip()


def _identity_text(value: str) -> str:
    return _clean_text(value).casefold()


def _dedupe_players(players: list[Player]) -> list[Player]:
    seen: set[tuple[str, str | None, str | None, int | None]] = set()
    unique: list[Player] = []
    for player in players:
        key = (_identity_text(player.name), player.number, player.position, player.age)
        if key in seen:
            continue
        seen.add(key)
        unique.append(player)
    return unique


def _dedupe_coaches(coaches: list[Coach]) -> list[Coach]:
    seen: set[tuple[str, str | None, int | None]] = set()
    unique: list[Coach] = []
    for coach in coaches:
        key = (_identity_text(coach.name), coach.role, coach.age)
        if key in seen:
            continue
        seen.add(key)
        unique.append(coach)
    return unique


def _read_json_if_exists(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(description="Scrape public H43 Lund squads from SportAdmin.")
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--source-url", default=None)
    parser.add_argument("--squad", choices=sorted(SQUADS), default="men")
    parser.add_argument("--all", action="store_true", help="Scrape or validate all configured squads.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--validate-only", action="store_true")
    mode.add_argument("--refresh-profixio", action="store_true", help="Refresh the saved Profixio data.")
    args = parser.parse_args()

    selected_squads = list(SQUADS.values()) if args.all else [SQUADS[args.squad]]
    if args.refresh_profixio:
        if args.output is not None or args.source_url is not None:
            parser.error("--refresh-profixio uses the configured Profixio URLs and cache path")
        _refresh_profixio_cache(selected_squads)
        print(f"Refreshed {PROFIXIO_CACHE_PATH}")
        return 0
    if args.output is not None and len(selected_squads) > 1:
        raise ScraperError("--output can only be used with a single --squad")
    if args.source_url is not None and len(selected_squads) > 1:
        raise ScraperError("--source-url can only be used with a single --squad")

    results: list[tuple[Path, dict[str, Any]]] = []
    if args.validate_only:
        for squad in selected_squads:
            output_path = args.output or squad.output_path
            document = _read_json_if_exists(output_path)
            if document is None:
                raise ScraperError(f"{output_path} does not exist")
            validate_document(document, squad=squad)
            results.append((output_path, document))
        for output_path, document in results:
            print(
                f"Validated {len(document['players'])} players and "
                f"{len(document['coaches'])} coaches in {output_path}"
            )
        return 0

    for squad in selected_squads:
        output_path = args.output or squad.output_path
        document = scrape_to_file(output_path, args.source_url, squad)
        results.append((output_path, document))
    for output_path, document in results:
        print(
            f"Wrote {len(document['players'])} players and "
            f"{len(document['coaches'])} coaches to {output_path}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

import json
import re
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from parsers.common import uid
from utils.calendar import create_calendar
from utils.ics import ICSEventBuilder


DATE_FORMATS = (
    "%Y-%m-%d",
    "%d.%m.%Y",
    "%d/%m/%Y",
    "%d %B %Y",
    "%d %b %Y",
    "%a, %d %b %Y",
    "%a %d %b %Y",
    "%d.%m.",
    "%d/%m",
    "%d %B",
    "%d %b",
)
DATE_PATTERN = re.compile(
    r"\b(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?\.?"
    r"|\d{1,2}\s+[A-Za-z]+\s+\d{4}|\d{1,2}\s+[A-Za-z]+)(?=\s|,|$)"
)
TIME_PATTERN = re.compile(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b")


def _season_year():
    today = date.today()
    return today.year if today.month >= 7 else today.year - 1


def _parse_start(value, fallback_text=""):
    value = str(value or "").strip()
    if value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.time() != time.min:
                return parsed
            date_value = parsed.date()
        except ValueError:
            date_value = None
    else:
        date_value = None

    text = f"{value} {fallback_text}".strip()
    date_match = DATE_PATTERN.search(text)
    time_match = TIME_PATTERN.search(text)
    if date_value is None and date_match:
        raw_date = date_match.group(0).strip()
        for date_format in DATE_FORMATS:
            try:
                parsed_date = datetime.strptime(raw_date, date_format).date()
                if parsed_date.year == 1900:
                    parsed_date = parsed_date.replace(year=_season_year())
                date_value = parsed_date
                break
            except ValueError:
                continue
    if date_value is None:
        return None

    if time_match:
        hour, minute = map(int, time_match.group(0).split(":"))
        return datetime.combine(date_value, time(hour, minute))
    return datetime.combine(date_value, time.min)


def _team_name(value):
    if isinstance(value, dict):
        value = value.get("name") or value.get("alternateName") or ""
    if isinstance(value, list):
        value = value[0] if value else ""
        return _team_name(value)
    return str(value or "").strip()


def _json_start(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return value

    # The Spengler Cup backend emits UTC timestamps without an offset.
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(ZoneInfo("Europe/Zurich")).replace(tzinfo=None)


def _json_game_records(value):
    if isinstance(value, list):
        for item in value:
            yield from _json_game_records(item)
    elif isinstance(value, str):
        text = value.strip()
        if text.startswith(("{", "[")):
            try:
                yield from _json_game_records(json.loads(text))
                return
            except json.JSONDecodeError:
                pass
        decoder = json.JSONDecoder()
        for match in re.finditer(r"[\[{]", text):
            try:
                payload, _ = decoder.raw_decode(text, match.start())
            except json.JSONDecodeError:
                continue
            yield from _json_game_records(payload)
            break
    elif isinstance(value, dict):
        keys = {re.sub(r"[^a-z]", "", str(key).lower()): item for key, item in value.items()}
        home = next(
            (keys[k] for k in ("hometeam", "hometeamname", "teamhome", "home") if k in keys),
            None,
        )
        away = next(
            (keys[k] for k in ("awayteam", "awayteamname", "teamaway", "visitor", "visitingteam") if k in keys),
            None,
        )
        start_key = next(
            (k for k in ("startdate", "datetime", "scheduledstart", "gametime", "time", "date") if k in keys),
            None,
        )
        start = keys.get(start_key) if start_key else None
        if home is not None and away is not None and start is not None:
            game_id = next(
                (keys[k] for k in ("gameid", "eventid", "id") if k in keys),
                None,
            )
            yield {
                "id": game_id,
                "home": _team_name(home),
                "away": _team_name(away),
                "start": _json_start(start) if start_key == "time" else start,
                "arena": keys.get("arena"),
                "fullpath": keys.get("fullpath"),
            }
        for item in value.values():
            if isinstance(item, (dict, list)):
                yield from _json_game_records(item)


def _embedded_json_games(soup):
    decoder = json.JSONDecoder()
    for script in soup.find_all("script"):
        text = script.string or script.get_text()
        if not text.strip():
            continue
        try:
            payload = json.loads(text)
            yield from _json_game_records(payload)
            continue
        except json.JSONDecodeError:
            pass

        for match in re.finditer(r"[\[{]", text):
            try:
                payload, _ = decoder.raw_decode(text, match.start())
            except json.JSONDecodeError:
                continue
            yield from _json_game_records(payload)
            break


def _attribute(element, names):
    for name in names:
        value = element.get(name)
        if value:
            return str(value).strip()
    return ""


def _table_game_record(row):
    cells = row.find_all("td", recursive=False)
    if len(cells) < 5:
        return None

    start = " ".join(cell.get_text(" ", strip=True) for cell in cells[:2])
    home = cells[2].get_text(" ", strip=True)
    away = cells[4].get_text(" ", strip=True)
    if not home or not away or not DATE_PATTERN.search(start):
        return None

    return {
        "id": _attribute(row, ("data-game-id", "data-event-id", "id")),
        "home": home,
        "away": away,
        "start": start,
    }


def _dom_game_record(element):
    home = _attribute(element, ("data-home-team", "data-home", "data-home-team-name"))
    away = _attribute(element, ("data-away-team", "data-away", "data-away-team-name"))
    if not home or not away:
        return None

    start = _attribute(element, ("data-start", "data-datetime", "data-date", "datetime"))
    if not start:
        time_tag = element.select_one("time[datetime]")
        if time_tag:
            start = time_tag.get("datetime", "")

    return {
        "id": _attribute(element, ("data-game-id", "data-event-id", "id")),
        "home": home,
        "away": away,
        "start": start,
        "arena": _attribute(element, ("data-arena",)),
        "fullpath": _attribute(element, ("data-fullpath",)),
    }


def _game_records(soup):
    yield from _embedded_json_games(soup)

    candidates = soup.select("tr, [data-home-team][data-away-team]")
    seen = set()
    for element in candidates:
        record = _table_game_record(element) if element.name == "tr" else None
        if not record:
            record = _dom_game_record(element)
        if not record:
            continue
        key = (record["away"].casefold(), record["home"].casefold(), str(record["start"]))
        if key in seen:
            continue
        seen.add(key)
        yield record


def _description(record):
    lines = ["Tournament: Spengler Cup"]
    fullpath = record.get("fullpath")
    if fullpath:
        lines.append(f"Game Center: {urljoin('https://www.spenglercup.ch', fullpath)}")
    lines.append("TV: TSN")
    lines.append("Streaming link not yet available")
    return "\n".join(lines)


def parse_spengler_cup_html(html):
    soup = BeautifulSoup(html, "html.parser")
    calendar = create_calendar()
    seen = set()

    for record in _game_records(soup):
        away, home = record["away"], record["home"]
        start = _parse_start(record.get("start"), record.get("text", ""))
        if not away or not home or not start:
            continue

        event_start = start.replace(tzinfo=None) if start.tzinfo else start
        event_key = (event_start.isoformat(), away.casefold(), home.casefold())
        if event_key in seen:
            continue
        seen.add(event_key)

        # Times without a zone are Swiss local time; store them as UTC.
        if start.tzinfo is None:
            start = start.replace(tzinfo=ZoneInfo("Europe/Zurich"))
        start = start.astimezone(timezone.utc)

        game_id = record.get("id") or "|".join(event_key)
        event_builder = (
            ICSEventBuilder()
            .uid(uid("spenglercup-", game_id))
            .start(start)
            .end(start + timedelta(hours=2, minutes=30))
            .summary(f"🏒 | {away} @ {home}")
            .description(_description(record))
        )
        arena = record.get("arena")
        if arena:
            event_builder.location(arena)
        event = event_builder.build()
        calendar.add_component(event)

    return calendar

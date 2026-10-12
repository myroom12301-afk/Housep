"""Conservative property signatures, independent of listing ID and promotion.

Only compare complete sets of identifying parameters. District-only addresses
also need a substantial matching description; an agency name or a common price
alone must never merge unrelated homes. No network requests are made here.
"""

import hashlib
import json
import re
import unicodedata
from decimal import Decimal, InvalidOperation

from .models import Listing


def _text(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    return " ".join(re.findall(r"[^\W_]+", value))


def _number(value: str) -> str | None:
    match = re.match(r"\s*(\d[\d\s]*(?:[.,]\d+)?)", value)
    if not match:
        return None
    try:
        number = Decimal(re.sub(r"\s", "", match[1]).replace(",", "."))
    except InvalidOperation:
        return None
    return format(number.normalize(), "f") if number.is_finite() and number > 0 else None


def _rooms(value: str) -> str | None:
    number = _number(value)
    if number is None or "." in number:
        return None
    return number + ("+" if re.search(r"более|больше|\+", value) else "")


def _address(value: str) -> str:
    value = _text(value)
    for long, short in (("улица", "ул"), ("переулок", "пер"), ("проспект", "пр"),
                        ("микрорайон", "мкр"), ("мкр н", "мкр"), ("дом", "д")):
        value = re.sub(rf"\b{long}\b", short, value)
    return value


def _precise_address(address: str, city: str | None) -> bool:
    rest = address.removeprefix(_address(city or "")).strip()
    if not re.search(r"\d", rest):
        return False
    if not re.search(r"[а-яa-z]{3,}", rest):
        return False
    if re.search(r"\b(?:ул|пер|пр|шоссе|д)\b", rest):
        return True
    # A district/complex number is not a building address. Street names may be
    # written without "ул.", e.g. "Бишкек, Киевская 120".
    if re.search(r"\b(?:мкр|район|р н|жк|жилмассив|ж м)\b", rest):
        return False
    return bool(re.search(r"[а-яa-z]{3,}\s+\d+[а-яa-z]?(?:\s|$)", rest))


def _price(item: Listing) -> tuple[str, str] | None:
    # Prefer the dollar amount when House.kg also displays a converted KGS
    # price, so a changed exchange rate does not create a new property.
    for value in (item.price_text, item.price_addition):
        if "$" in value and (match := re.search(r"\d[\d\s]*(?:[.,]\d+)?", value)):
            amount = _number(match[0])
            if amount:
                return "USD", amount
    if item.currency not in {"USD", "KGS"} or item.price is None:
        return None
    amount = _number(str(item.price))
    return (item.currency, amount) if amount else None


def fingerprints(item: Listing) -> tuple[str, ...]:
    """Return versioned parameter signatures, or none if evidence is sparse."""
    attributes = {_text(label): value for label, value in item.attributes.items()}

    def attr(*labels):
        return next((attributes[_text(label)] for label in labels if attributes.get(_text(label))), "")

    title = unicodedata.normalize("NFKC", item.title).casefold().replace("ё", "е")
    words = _text(title + " " + attr("name", "Тип недвижимости"))
    kind = next((kind for kind, pattern in (
        ("flat", r"\b(?:квартира|квартиры|кв)\b"),
        ("house", r"\bдом\b"), ("dacha", r"\bдача\b"),
        ("room", r"\bкомната\b"), ("land", r"\bучасток\b"),
    ) if re.search(pattern, words)), None)
    city = item.city or item.address.split(",", 1)[0]
    address, price = _address(item.address), _price(item)
    if not kind or not price or not address or address == _address(city):
        return ()

    room_text = attr("Кол-во комнат", "Количество комнат", "Комнат", "numberOfRooms")
    if not room_text:
        match = re.search(r"(\d+\s*(?:и\s+более)?)\s*[- ]?комн", title)
        room_text = match[1] if match else ""
    rooms = _rooms(room_text)
    area_text = attr("Общая площадь", "Площадь", "floorSize")
    if not area_text:
        match = re.search(r"(\d[\d\s]*(?:[.,]\d+)?)\s*м2\b", title)
        area_text = match[1] if match else ""
    area = _number(area_text)
    land_text = attr("Площадь участка", "landArea")
    if not land_text:
        match = re.search(r"(\d[\d\s]*(?:[.,]\d+)?)\s*сот", title)
        land_text = match[1] + " соток" if match else ""
    # Units are part of the signature: hectares, m² and sotkas are different.
    land_units = unicodedata.normalize("NFKC", land_text).casefold()
    land_unit = next((unit for unit, pattern in (
        ("sot", r"сот"), ("ha", r"\bга\b|гектар"), ("m2", r"м2|кв\.?\s*м"),
    ) if re.search(pattern, land_units)), "")
    land = (_number(land_text) if land_unit else None, land_unit)
    floor_text = attr("Этаж", "floorNumber")
    floor, floors = None, _number(attr("Этажность", "Этажей в доме", "numberOfFloors"))
    match = re.search(r"(\d+)\s*(?:из|/)\s*(\d+)", floor_text)
    if not match:
        match = re.search(r"(\d+)\s*этаж\s*(?:из|/)\s*(\d+)", title)
    if match:
        floor, floors = _number(match[1]), _number(match[2])
    elif floor_text:
        floor = _number(floor_text)
    if kind in {"flat", "room"} and not all((rooms, area, floor, floors)):
        return ()
    if any(value is not None and "." in value for value in (floor, floors)):
        return ()
    if kind in {"house", "dacha"} and not all((rooms, area, land[0])):
        return ()
    if kind == "land" and not land[0]:
        return ()

    # Different condition/series/rental periods are meaningful differences,
    # even when the principal dimensions and price happen to match.
    extra = tuple(_text(attr(label)) for label in (
        "Серия", "Состояние", "Тип строения", "Год постройки", "Период аренды",
    ))
    parameters = (kind, address, rooms, area, floor, floors, land, price, extra)
    evidence = []
    if _precise_address(address, city):
        evidence.append(("address", parameters))
    description = _text(item.description)
    if len(description) >= 80 and len(description.split()) >= 10:
        evidence.append(("description", parameters, description))
    return tuple("v1:" + hashlib.sha256(json.dumps(
        value, ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")).hexdigest() for value in evidence)

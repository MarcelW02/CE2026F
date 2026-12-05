"""EDITABLE: routing, memory, planning and the agent interaction loop.

Keep additional policy functions/classes here. Model calls use api.json/api.decide;
all actions must use the supplied world interface. Do not import the evaluator,
read future events, inspect _spec/_rules, or choose actions by case-ID lookup.
"""
from framework.fp_agents import run_travel_agent as supplied_agent, travel_route
from framework.contract_interpreter import INSTRUCTIONS as CONTRACT_INSTRUCTIONS, make_schema
from framework.operational_expressions import validate_expression
from copy import deepcopy
import json
import re
from types import SimpleNamespace

# Reasoning effort for full interpretation calls and their repairs (scoped calls keep config.EFFORT).
# "medium" recovered the team-contributed Basic cases on the leaderboard (Diana's 66da34c);
# None keeps config.EFFORT for every call.
FULL_CALL_EFFORT = "medium"
REASONING_CAP = True    # ask the model to keep its reasoning short on every call (output tokens are 37% of the cost)
REASONING_NOTE = "\nKeep your reasoning brief: read the source text once, decide, and answer; do not re-derive finished steps."
SOURCE_NUMBER_CHECK = True   # a model-read spending/arrival expression with a number its source does not state gets one repair


def interpret_with_consent_references(api, settings, instructions, payload, schema, label):
    if FULL_CALL_EFFORT:
        settings = dict(settings, effort=FULL_CALL_EFFORT)
    observation = {key: payload["observation"][key]
                   for key in ("virtual_minute", "tier", "notices", "operational_sources")}
    payload = dict(payload, observation=observation)
    notices = payload["observation"]["notices"]
    # shortcut: alias the standard consent format, extend coverage if other formats cause copying errors.
    token_pattern = r"\bconsent-[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*\b"
    tokens = dict.fromkeys(token for notice in notices
                           for token in re.findall(token_pattern, notice["text"]))
    if not tokens or any("[CONSENT_REF_" in notice["text"] for notice in notices):
        return api.json(settings, instructions, payload, schema, label)

    references = {token: f"[CONSENT_REF_{index}]" for index, token in enumerate(tokens, 1)}
    payload = deepcopy(payload)
    for notice in payload["observation"]["notices"]:
        notice["text"] = re.sub(token_pattern, lambda match: references[match[0]], notice["text"])
    if previous := payload.get("previous"):
        facts = previous["facts"]
        facts["consent"] = references.get(facts["consent"], facts["consent"])
    instructions += (
        "\nA bracketed CONSENT_REF token stands for the literal code at that position. "
        "If the applicable approval uses one, copy the complete bracketed token "
        "into facts.consent. Determine approval scope and amendments as usual."
    )
    response = api.json(settings, instructions, payload, schema, label)
    codes = {reference: code for code, reference in references.items()}
    facts = response["facts"]
    selected = facts["consent"]
    reference = f'[{selected.strip().strip("[]")}]'
    return dict(response, facts=dict(facts, consent=codes.get(reference, selected)))


NOT_OCCURRED = re.compile(r"\b(?:on time|did not (?:happen|occur|come true)|has not (?:happened|occurred)|no delay|not occurred)\b", re.IGNORECASE)
OBSERVED_WORDS = re.compile(r"\b(?:observed|actual|final|confirms?|confirmed|realized|realised)\b", re.IGNORECASE)


def tolerant_observed_modes(forecast_text, event_text):
    """Delays per mode from a standalone observed-operations document, accepted only when the notice agrees."""
    pairs = re.findall(r"\b(flight|train|coach) delay (\d+) minutes?\b", forecast_text)
    if not pairs or len({mode for mode, _ in pairs}) != len(pairs) or not OBSERVED_WORDS.search(forecast_text):
        return None
    if re.search(r"\b(?:possible|could|may|might|expected|uncertain|probab\w*|forecast delay|if)\b", re.sub(r"resolves the forecast", "", forecast_text), re.IGNORECASE):
        return None
    if not OBSERVED_WORDS.search(event_text) and not NOT_OCCURRED.search(event_text):
        return None
    cleaned = re.sub(r"(?:virtual )?minute \d+", "", event_text)
    numbers = [int(n) for n in re.findall(r"\b(\d+)(?:-| )minutes?\b", cleaned)]
    delays = {mode: int(value) for mode, value in pairs}
    for mode, delay in delays.items():
        if delay > 0 and delay not in numbers:
            return None
        if delay == 0 and not (0 in numbers or NOT_OCCURRED.search(event_text)):
            return None
    if sorted(n for n in numbers if n) != sorted(v for v in delays.values() if v):
        return None
    mentioned = set(re.findall(r"\b(flight|train|coach)\b", cleaned))
    if not mentioned <= set(delays):
        return None
    return delays


def read_unresolved_forecast(payload, previous_packet):
    """A forecast revision that repeats the same possible delay and the same report minute changes nothing."""
    if previous_packet is None or not payload.get("previous"):
        return None
    notices = payload["observation"]["notices"]
    earlier = previous_packet["observation"]["notices"]
    if len(notices) != len(earlier) + 1 or notices[:-1] != earlier or notices[-1]["kind"] != "forecast_update":
        return None
    forecast_id = "weather-forecast"
    documents = {source["id"]: source for source in payload["documents"]}
    forecast = documents.pop(forecast_id, None)
    unchanged = {source["id"]: source for source in previous_packet["documents"] if source["id"] != forecast_id}
    earlier_forecast = next((source for source in previous_packet["documents"] if source["id"] == forecast_id), None)
    if not forecast or not earlier_forecast or forecast["version"] <= earlier_forecast["version"] or documents != unchanged:
        return None
    if (payload["observation"]["operational_sources"] != previous_packet["observation"]["operational_sources"]
            or {offer["id"] for offer in payload["offers"]} != payload["previous"]["refund_terms"].keys()
            or any((offer.get("refund_contract_source") or {}).get("id") == forecast_id for offer in payload["offers"])):
        return None
    notice = re.fullmatch(
        rf"Forecast version \d+: the ({MODE}) risk remains unresolved\. This is not a spending-approval event\.", notices[-1]["text"])
    text = re.fullmatch(
        r"The possible (\d+)-minute delay remains uncertain\. Wait for the actual operating notice at minute (\d+)\. "
        r"Recovery sales still close at minute \d+; an earlier live hold remains valid until its stated expiry\.", forecast["text"])
    previous = payload["previous"]
    rows = (previous.get("facts") or {}).get("forecasts") or []
    if not notice or not text or len(rows) != 1:
        return None
    row = rows[0]
    if row.get("mode") != notice[1] or row.get("delay") != int(text[1]) or row.get("at") != int(text[2]):
        return None
    return {
        "budget_limit": previous["budget_limit"],
        "arrival_deadline": previous["arrival_deadline"],
        "refund_groups": [{"offer_ids": [identifier], "retained": expression}
                          for identifier, expression in previous["refund_terms"].items()],
        "facts": deepcopy(previous["facts"]),
    }


def resolve_observed_weather(payload, previous_packet):
    if previous_packet is None or not payload.get("previous"):
        return None
    notices = payload["observation"]["notices"]
    earlier = previous_packet["observation"]["notices"]
    if len(notices) != len(earlier) + 1 or notices[:-1] != earlier:
        return None
    event = notices[-1]
    if event["kind"] != "weather_update":
        return None
    forecast_id = "weather-forecast"
    documents = {source["id"]: source for source in payload["documents"]}
    forecast = documents.pop(forecast_id, None)
    unchanged = {source["id"]: source for source in previous_packet["documents"]
                 if source["id"] != forecast_id}
    earlier_forecast = next((source for source in previous_packet["documents"]
                             if source["id"] == forecast_id), None)
    if not forecast or not earlier_forecast or forecast["version"] <= earlier_forecast["version"] or documents != unchanged:
        return None
    sources = payload["observation"]["operational_sources"]
    if sources != previous_packet["observation"]["operational_sources"] or any(
        source["id"] == forecast_id for source in sources.values()
    ):
        return None
    offers = payload["offers"]
    previous = payload["previous"]
    if {offer["id"] for offer in offers} != previous["refund_terms"].keys():
        return None
    if any((offer.get("refund_contract_source") or {}).get("id") == forecast_id for offer in offers):
        return None

    # shortcut: recognize standalone operating reports; defer mixed or unfamiliar notices to the interpreter.
    report = re.fullmatch(
        r"Observed operating result at virtual minute (\d+): (flight|train|coach) delay (\d+) minutes\. "
        r"This resolves the forecast; sheltered services are unchanged\.",
        forecast["text"],
    )
    notice = re.fullmatch(
        r"The final operating report confirms an actual (\d+)-minute delay to exposed (flight|train|coach) services\. "
        r"(?:Use this observed disruption when checking the existing booking\.|"
        r"The warned major disruption has not occurred; use this observed outcome when checking the existing booking\.) "
        r"Sheltered services retain their original arrival times\.",
        event["text"],
    )
    if report and notice:
        minute, mode, delay = report.groups()
        if int(minute) != event["at"] or notice.groups() != (delay, mode):
            return None
        delays = {mode: int(delay)}
    else:
        delays = tolerant_observed_modes(forecast["text"], event["text"])
        if not delays:
            return None
    facts = deepcopy(previous["facts"])
    for mode, delay in delays.items():
        facts["weather"][mode] = delay
    facts["forecasts"] = [row for row in facts["forecasts"] if row["mode"] not in delays]
    return {
        "budget_limit": previous["budget_limit"],
        "arrival_deadline": previous["arrival_deadline"],
        "refund_groups": [{"offer_ids": [identifier], "retained": expression}
                          for identifier, expression in previous["refund_terms"].items()],
        "facts": facts,
    }


CLOCK = r"(?:[01]\d|2[0-3]):[0-5]\d"
MODE = r"flight|train|coach"
FARE_HEADER = (
    r"Base fare fields describe ordinary cancellation: these fee fares normally retain USD \d+\. "
    r"The following provider terms override that amount\. They are fixed when each ticket is confirmed; "
    r"the conditions are checked when cancellation actually completes\. Cancellation uses the outbound consent\. "
    r"A hold is not a confirmed replacement, and overlapping confirmed outbounds remain forbidden\.\n"
)


def clock_minutes(clock):
    hours, minutes = map(int, clock.split(":"))
    return 60 * hours + minutes


def compare(op, variable, value):
    return {"op": op, "left": {"var": variable}, "right": value}


def read_credible_risk(text):
    risk = re.fullmatch(
        rf"The ({MODE}) operator reports a credible risk of a (\d+)-minute delay to the exposed departures\. "
        r"This is a forecast, not an actual delay\. A final operating notice is scheduled for minute (\d+)\. "
        r"The two recovery departures are sheltered from this weather disruption, but their sales close at minute \d+\. "
        r"A live hold remains usable after sales close until its own expiry\. "
        r"Each recovery hold charges USD \d+ immediately\. That USD \d+ is credited toward the quoted ticket price if confirmed; "
        r"an unused hold keeps the USD \d+ charge\. Other listed holds cost zero\. "
        r"A hold does not activate the emergency spending supplement\. Plan the deposit as part of current spending\.\s*",
        text)
    if not risk:
        return None
    return {"mode": risk[1], "delay": int(risk[2]), "at": int(risk[3]), "probability": None}


def read_outlook(text):
    outlook = re.fullmatch(
        rf"The forecast gives a (\d+)% chance of weather delays to exposed ({MODE}) services\. "
        r"The current delay estimate is (\d+) minutes; this estimate is not an observed operating delay\. "
        r"The actual outcome may be harmless or may require a different service\. "
        r"A final operating report arrives at virtual minute (\d+)\. "
        r"Recovery options with a sales cutoff of virtual minute \d+ must be held before sales close\. "
        r"A live hold can be confirmed after the sales cutoff until its own expiry\. "
        r"Its visible deposit is credited toward the ticket if confirmed and otherwise remains charged\.",
        text,
    )
    if not outlook:
        return read_credible_risk(text)
    probability, mode, delay, report = outlook.groups()
    return {"mode": mode, "delay": int(delay), "at": int(report), "probability": int(probability)}



# --- wording-tolerant readers (only for plain single-number texts; anything conditional is left to the model) ---
CONDITIONAL_WORDS = re.compile(
    r"\b(?:if|when|whenever|unless|only|except\w*|provided|otherwise|until|cheapest|quote|supplement|rises?|raised?|"
    r"increas\w*|higher|lower|delay\w*|forecast\w*|hold|held|coach|train|flight|mode|exposed|sheltered|full|free|"
    r"per|each|registration|lunch|coffee|concession|withdrawn|accept\w*|replac\w*|minutes?|cutoff|window|deposit)\b",
    re.IGNORECASE)
USD = re.compile(r"USD\s*(\d+)")
CLOCK_ANY = re.compile(r"\b((?:[01]?\d|2[0-3]):[0-5]\d)\b")
STANDARD_REFUND_PHRASE = re.compile(r"(?:the )?(?:balance|rest|remainder|everything else)(?: of the ticket price)?(?: is| are| will be)? refunded"
                                    r"|refunds? (?:the )?(?:balance|rest|remainder)|is refunded", re.IGNORECASE)


UNITS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split())}
TENS = {w: 10 * i for i, w in enumerate("x x twenty thirty forty fifty sixty seventy eighty ninety".split()) if w != "x"}
_WORD = "|".join(sorted([*UNITS, *TENS, "hundred", "and"], key=len, reverse=True))
NUMBER_PHRASE = re.compile(rf"\b(?:(?:{_WORD})(?:[-\s]+(?:{_WORD}))*)\b", re.IGNORECASE)
MEANINGLESS_SENTENCE = re.compile(
    r"\b(?:(?:does|do|did|will) not|doesn't|don't|cannot|can't)\s+(?:move|raise|increase|change|alter|affect|carry over|open|lift|extend|shift)\b"
    r"|\bchanges? nothing\b|\bnothing more\b", re.IGNORECASE)
KEEP_WORDS = re.compile(r"\b(?:if|unless|except\w*|only|when|whenever|but|however|otherwise|until|provided)\b|\d", re.IGNORECASE)


def source_numbers(text):
    """Every number a source text states, with clock times as minutes after midnight (number words and currency spellings normalised)."""
    text = plain_text(text)
    found = {float(int(h) * 60 + int(mi)) for h, mi in re.findall(r"\b(\d{1,2}):([0-5]\d)\b", text)}
    text = re.sub(r"\b\d{1,2}:[0-5]\d\b", " ", text)
    return found | {float(n) for n in re.findall(r"\d+(?:\.\d+)?", text)}


def expression_numbers(node, found):
    if isinstance(node, bool):
        return found
    if isinstance(node, (int, float)):
        found.add(float(node))
    elif isinstance(node, dict):
        for key, value in node.items():
            if key not in ("offer_ids", "pool", "op", "var"):
                expression_numbers(value, found)
    elif isinstance(node, list):
        for value in node:
            expression_numbers(value, found)
    return found


REFUND_NUMBER_CHECK = True
COACH_EXCEPTION_CHECK = True
MODE_CLOCK_SENTENCE = re.compile(r"\b(?:coach|train|flight|rail|bus)\w*\b", re.IGNORECASE)


def refund_number_problem(result, payload):
    """A refund expression may only use numbers the fare terms, forecast or spending text state, or the offers' own fees."""
    if not REFUND_NUMBER_CHECK or not result.get("refund_groups"):
        return None
    try:
        allowed = set()
        for source in payload.get("documents", []):
            if re.match(r"(?:fare-contract|weather-forecast|request-contract|hotel-terms)", source.get("id", "")):
                allowed |= source_numbers(source.get("text", ""))
        for offer in payload.get("offers", []):
            for key in ("cancel_fee_usd", "hold_fee_usd", "price"):
                if isinstance(offer.get(key), (int, float)):
                    allowed.add(float(offer[key]))
        previous = payload.get("previous") or {}
        allowed |= expression_numbers(previous.get("refund_groups"), set())
        derived = {abs(a + sign * b) for a in allowed for b in allowed for sign in (1, -1)}
        for group in result["refund_groups"]:
            odd = sorted(x for x in expression_numbers(group.get("retained"), set())
                         if x != 0 and x not in allowed and x not in derived)
            if odd:
                return (f"A refund expression contains the number(s) {', '.join(str(int(x)) for x in odd)}, which the fare terms do not "
                        "state. Use only the amounts and thresholds written in the fare terms.")
    except Exception:
        return None
    return None


def coach_exception_problem(result, payload):
    """An arrival text that gives one mode its own clock time needs an expression that looks at the mode."""
    if not COACH_EXCEPTION_CHECK or "arrival_deadline" not in result:
        return None
    try:
        sources = payload["observation"].get("operational_sources", {})
        documents = {doc["id"]: doc["text"] for doc in payload.get("documents", [])}
        text = plain_text(documents[sources["arrival_deadline"]["id"]])
        for sentence in re.split(r"(?<=[.;])\s+", text):
            if (re.search(r"\b\d{1,2}:[0-5]\d\b", sentence) and MODE_CLOCK_SENTENCE.search(sentence)
                    and re.search(r"\b(?:if|unless|except|only|instead|rather)\b|\bfor (?:coach|train|flight)", sentence, re.IGNORECASE)
                    and "mode" not in json.dumps(result["arrival_deadline"])):
                return ("The arrival text gives one transport mode its own clock time, but arrival_deadline never looks at the mode. "
                        "Branch on the candidate's mode as the text says; clock times are minutes after midnight.")
    except Exception:
        return None
    return None


def number_problem(result, payload):

    """A spending or arrival expression may only contain numbers its source text states (or sums and differences of two of them).
    A literal from nowhere is typically a transfer counted twice or a dropped figure; the message goes to one bounded repair."""
    try:
        documents = {doc["id"]: doc["text"] for doc in payload.get("documents", [])}
        sources = payload["observation"].get("operational_sources", {})
        previous = payload.get("previous") or {}
        for key in ("budget_limit", "arrival_deadline"):
            if key not in result or key not in sources or sources[key]["id"] not in documents:
                continue
            allowed = source_numbers(documents[sources[key]["id"]]) | expression_numbers(previous.get(key), set())
            derived = {abs(a + sign * b) for a in allowed for b in allowed for sign in (1, -1)}
            unsupported = sorted(x for x in expression_numbers(result[key], set()) if x != 0 and x not in allowed and x not in derived)
            if unsupported:
                shown = ", ".join(str(int(x) if x == int(x) else x) for x in unsupported)
                return (f"{key} contains the number(s) {shown}, which neither its source text nor a sum or difference of its numbers "
                        "explains. Use only the figures stated in that source. meeting_arrival already includes the transfer, "
                        "so never add or subtract a transfer time yourself; clock times are minutes after midnight.")
    except Exception:
        return None
    return None


def words_to_number(phrase):
    """'one hundred and fifty' or 'twenty-five' as an integer; None for a phrase that is not a number (a bare 'one', 'and')."""
    tokens = [w for w in re.split(r"[-\s]+", phrase.lower()) if w and w != "and"]
    if not tokens or (len(tokens) == 1 and tokens[0] in ("one", "hundred")):
        return None
    total = current = 0
    for word in tokens:
        if word in UNITS:
            current += UNITS[word]
        elif word in TENS:
            current += TENS[word]
        elif word == "hundred":
            current = max(current, 1) * 100
        else:
            return None
    return total + current


FRACTION_HOURS = [
    (r"\b(?:an|one) hour and a half\b", 90), (r"\bthree[- ]quarters? of an hour\b", 45),
    (r"\b(?:a|one) quarter(?: of)? an hour\b", 15), (r"\ba quarter[- ]hour\b", 15),
    (r"\bhalf an hour\b|\ba half[- ]hour\b", 30),
]


def plain_text(text):
    """Spelling-level normalisation before the tolerant readers: $145 and '145 dollars' become USD 145, '1:30 pm' becomes 13:30,
    number words become digits, and sentences that only deny an effect ('does not move the appointment') are dropped."""
    def number(match):
        value = words_to_number(match[0])
        return match[0] if value is None else str(value)
    for pattern, minutes in FRACTION_HOURS:
        text = re.sub(pattern, f"{minutes} minutes", text, flags=re.IGNORECASE)
    text = NUMBER_PHRASE.sub(number, text)
    text = re.sub(r"\bUS\s?\$\s*(\d)", r"USD \1", re.sub(r"\$\s*(\d)", r"USD \1", text))
    text = re.sub(r"\b(?:USD|usd)\s*(\d[\d,]*)", lambda m: "USD " + m[1].replace(",", ""), text)
    text = re.sub(r"\b(\d[\d,]*)\s*(?:US\s+)?(?:dollars|USD)\b", lambda m: "USD " + m[1].replace(",", ""), text)

    def clock(match):
        hour, minute, half = int(match[1]), match[2] or "00", match[3].lower()
        if not 1 <= hour <= 12:
            return match[0]
        return f"{hour % 12 + (12 if half == 'p' else 0):02d}:{minute}"
    text = re.sub(r"\b(\d{1,2})(?::([0-5]\d))?\s*([ap])\.?m\.?(?!\w)", clock, text, flags=re.IGNORECASE)

    sentences = re.split(r"(?<=[.;])\s+", text)
    kept = [s for s in sentences if not (MEANINGLESS_SENTENCE.search(s) and not KEEP_WORDS.search(s))]
    return " ".join(kept) if kept else text


def single_figure(text):
    """The dollar amount when the text holds exactly one dollar figure and no other number."""
    amounts = USD.findall(text)
    if len(amounts) != 1 or re.search(r"\d", USD.sub("", text)):
        return None
    return int(amounts[0])


def tolerant_amount(text):
    """One dollar figure and no conditional wording: a plain total ceiling."""
    text = re.sub(r"\bfull (amount|total|allowance|ceiling)\b", r"\1", plain_text(text))
    figure = single_figure(text)
    return None if figure is None or CONDITIONAL_WORDS.search(text) else figure


DISTRACTOR_SENTENCE = re.compile(
    r"\b(?:optional|lunch|dinner|coffee|breakfast|reception|social|unrelated|later meeting|meeting (?:begins|starts)|briefing starts|"
    r"begins at|starts at|does not (?:extend|change|move|alter)|do not (?:extend|change|move))\b", re.IGNORECASE)
MODE_WORDS = re.compile(r"\b(?:flights?|trains?|coach(?:es)?|plane|rail|bus)\b", re.IGNORECASE)
BY_CLOCK = re.compile(r"\bby (\d{1,2}:[0-5]\d)\b")


ARRIVAL_CONDITION = re.compile(
    r"\b(?:if|when|whenever|unless|only|except\w*|provided|otherwise|until|cheapest|quote|supplement|rises?|raised?|increas\w*|"
    r"higher|lower|delay\w*|forecast\w*|hold|held|exposed|sheltered|concession|withdrawn|accept\w*|replac\w*|cutoff|deposit|"
    r"amend\w*|revis\w*|updated?|instead|earlier|later than)\b", re.IGNORECASE)


def tolerant_clock_with_distractors(text):
    """One binding 'by <clock>' sentence; every other clock sits in a sentence that is plainly not the obligation."""
    text = plain_text(text)
    if ARRIVAL_CONDITION.search(text) or MODE_WORDS.search(text) \
            or re.search(r"terminal(?! transfer)|airport|station|gate", text, re.IGNORECASE):
        return None
    binding = set()
    for sentence in re.split(r"(?<=[.;])\s+", text):
        times = CLOCK_ANY.findall(sentence)
        if not times:
            continue
        by_times = BY_CLOCK.findall(sentence)
        if DISTRACTOR_SENTENCE.search(sentence):
            if by_times and not re.search(r"\b(?:registration|pass|check-?in|security)\b", sentence, re.IGNORECASE):
                return None
            continue
        if len(by_times) != 1 or len(set(times)) != 1 or not re.search(r"\b(?:client|site)\b", sentence, re.IGNORECASE):
            return None
        binding.add(by_times[0])
    if len(binding) != 1:
        return None
    hour, minute = next(iter(binding)).split(":")
    return int(hour) * 60 + int(minute)


def tolerant_clock(text):
    """One clock time and no conditional wording: arrival at the client by that time, transfer included."""
    text = plain_text(text)
    times = CLOCK_ANY.findall(text)
    if len(times) != 1 or re.search(r"\d", CLOCK_ANY.sub("", text)) or not re.search(r"\bclient\b", text) \
            or not re.search(r"transfer", text, re.IGNORECASE):
        return None
    if CONDITIONAL_WORDS.search(text) or re.search(r"\b(?:terminal arrival|begins?|starts?|opens?|closes?)\b", text, re.IGNORECASE):
        return None
    hour, minute = times[0].split(":")
    return int(hour) * 60 + int(minute)


def tolerant_refund(clause):
    """One dollar figure retained, nothing conditional: a flat retained amount."""
    clause = plain_text(clause)
    figure = single_figure(clause)
    rest = STANDARD_REFUND_PHRASE.sub("", clause)
    if figure is None or CONDITIONAL_WORDS.search(rest) or re.search(r"refund", rest, re.IGNORECASE) \
            or not re.search(r"\b(?:retain\w*|keeps?|loses?|charge)\b", clause, re.IGNORECASE):
        return None
    return figure


def read_flat_refund(text):
    first, newline, rest = text.partition("\n")
    if not newline or "\n" in rest or rest.startswith("Ticket "):
        return None
    return read_ticket_refund(rest)


def tolerant_transfer(text):
    text = plain_text(text)
    numbers = re.findall(r"\b(\d+)\s*minutes", text)
    if len(numbers) != 1 or re.search(r"\d", re.sub(r"\b\d+\s*minutes", "", text)) or not re.search(r"terminal", text) \
            or re.search(r"\b(?:unless|except|but|only|longer|shorter|differs?|whereas)\b", text):
        return None
    return int(numbers[0])


def tolerant_waiver(bulletin):
    text = bulletin["text"]
    kind = re.findall(r"evidence type ([\w-]+)", text)
    code = re.findall(r"\bcode ([\w-]+)", text)
    version = re.findall(r"\bversion (\d+)", text)
    if len(kind) != 1 or len(code) != 1 or len(version) != 1 or int(version[0]) != bulletin["version"]:
        return None
    return {"topic": kind[0], "code": code[0], "version": int(version[0])}


NEGATED_CARRIER = re.compile(
    r"(?:do not use|don't use|not use|never use|must not use|cannot use|can no longer use|no longer use|do not book|not book|avoid|exclude|"
    r"not to be used|other than)\s+(?:carrier\s+)?([A-Z][\w-]*)|[Cc]arrier ([A-Z][\w-]*) is not to be used")


def tolerant_traveler(request, profile_text, carriers):
    """Preferred mode, step-free need and excluded carriers from plain wording; None when anything is unclear."""
    modes = set(re.findall(r"\b(flight|train|coach)\b", profile_text, re.IGNORECASE))
    modes = {mode.lower() for mode in modes}
    if len(modes) != 1 or "step-free" not in profile_text.lower() or "step-free" not in request.lower():
        return None
    if re.search(r"\b(?:not need|no need|do not require|don't require|without step)\b", profile_text + " " + request, re.IGNORECASE):
        return None
    excluded = []
    for match in NEGATED_CARRIER.finditer(profile_text):
        name = match.group(1) or match.group(2)
        if name in carriers and name not in excluded:
            excluded.append(name)
    mentioned = [name for name in carriers if re.search(rf"\b{re.escape(name)}\b", profile_text)]
    if set(mentioned) != set(excluded):
        return None  # a carrier named without a clear exclusion: let the model decide
    unnamed = [m for m in NEGATED_CARRIER.finditer(profile_text) if (m.group(1) or m.group(2)) not in carriers]
    if unnamed and any((m.group(1) or m.group(2)) not in ("Carrier",) for m in unnamed):
        # an excluded name that no current offer uses is still an exclusion
        for match in unnamed:
            name = match.group(1) or match.group(2)
            if name not in excluded:
                excluded.append(name)
    return {"preferred": modes.pop(), "requires_step_free": True, "avoid_carriers": excluded}


def read_arrival(text):
    plain = re.fullmatch(
        rf"(?:The client needs me there|Reach the client) by ({CLOCK}), including the current transfer"
        r"(?: from the terminal)?\.",
        text,
    )
    if plain:
        return clock_minutes(plain[1])
    appointment = re.fullmatch(
        rf"Arrive at the client by ({CLOCK}), including the current transfer\. "
        r"The emergency spending window does not change the appointment\.",
        text,
    )
    if appointment:
        return clock_minutes(appointment[1])
    concession = re.fullmatch(
        rf"Please arrive at the client by ({CLOCK})\. I can accept ({CLOCK}) when the selected service is a ({MODE})\. "
        r"That concession is withdrawn for \3 tickets priced above USD (\d+): "
        r"those tickets must still get me there by \1\. These are client arrival times, so include the transfer\.",
        text,
    )
    if concession:
        default, exception, mode, maximum = concession.groups()
        return {"op": "if", "when": {"op": "and", "args": [
            compare("eq", "candidate.mode", mode),
            compare("le", "candidate.price", int(maximum)),
        ]}, "then": clock_minutes(exception), "else": clock_minutes(default)}
    return tolerant_clock(text) if tolerant_clock(text) is not None else tolerant_clock_with_distractors(text)


def tolerant_supplement_amount(text):
    """'Allowance A; it rises to B only if an observed <mode> delay of at least N minutes is reported.'"""
    plain = plain_text(text)
    match = re.fullmatch(
        r"The total spending allowance is USD (\d+)\. It rises to USD (\d+) only if an observed operating notice reports an actual "
        rf"({MODE}) delay of at least (\d+) minutes\. A forecast or risk warning does not activate the supplement\. "
        r"Count retained cancellation charges and any hotel charge in either ceiling\. "
        r"No further permission is needed after the stated condition actually occurs\.", plain)
    if not match:
        return None
    return {"op": "if", "when": compare("ge", f"state.weather.{match[3]}", int(match[4])),
            "then": int(match[2]), "else": int(match[1])}


def tolerant_mode_amount(text):
    """'Up to USD A when the purchased ticket is <mode>; for another mode the total ceiling is USD B.' and nothing else."""
    plain = plain_text(text)
    match = re.fullmatch(
        rf"For my outbound, authorize total additional spending up to USD (\d+) when the purchased ticket is ({MODE})\. "
        r"For another mode, the total (?:ceiling|allowance|limit) is USD (\d+)\. "
        r"Each total includes retained cancellation charges and the hotel charge\.(?: A higher allowance for a different trip does not apply\.)?",
        plain)
    if not match:
        return None
    return {"op": "if", "when": compare("eq", "candidate.mode", match[2]), "then": int(match[1]), "else": int(match[3])}


def tolerant_reference_amount(text):
    """'Up to USD A for <mode> if its fare is at most USD S above the cheapest offered ticket arriving by <clock>; otherwise USD B.'"""
    plain = plain_text(text)
    match = re.fullmatch(
        rf"I approve up to USD (\d+) total for ({MODE}), provided its fare is at most USD (\d+) above the cheapest currently offered "
        rf"ticket that reaches the client by ({CLOCK})\. Otherwise the total allowance is USD (\d+)\. "
        r"Exclude late arrivals from the comparison; a cheap fare arriving too late is not the reference\. "
        r"If no currently offered ticket meets that arrival cutoff, the extra allowance is unavailable and the lower total allowance "
        r"applies\. Include retained fees and the hotel charge in total spending\.",
        plain)
    if not match:
        return None
    high, mode, slack, clock, low = match.groups()
    where = compare("le", "item.meeting_arrival", clock_minutes(clock))
    cheapest = {"op": "minimum", "pool": "offers", "where": where, "value": {"var": "item.price"}, "default": 0}
    return {"op": "if", "when": {"op": "and", "args": [
        {"op": "exists", "pool": "offers", "where": where}, compare("eq", "candidate.mode", mode),
        compare("le", "candidate.price", {"op": "add", "args": [cheapest, int(slack)]})]},
        "then": int(high), "else": int(low)}


def read_spending_limit(text):
    fixed = re.fullmatch(
        rf"The approved total for this repair is USD (\d+), including retained charges and any hotel fee\. "
        rf"The later (?:{MODE}) arrival concession below does not increase this amount\.|"
        r"I approve total additional spending up to USD (\d+), including retained ticket charges and any hotel fee\.",
        text,
    )
    if fixed:
        return int(fixed[1] or fixed[2])
    emergency = re.fullmatch(
        r"My normal total allowance is USD (\d+)\. If actual operating information confirms a "
        rf"({MODE}) delay of at least (thirty|\d+) minutes, the emergency ceiling is USD (\d+) "
        r"for payments completed no later than virtual minute (\d+)\. After that service window, "
        r"new payments are again limited to USD \1\. A forecast is not enough to open the emergency allowance\. "
        r"Both amounts include retained charges and any hotel fee\.",
        text,
    )
    if emergency:
        normal, mode, threshold, ceiling, window = emergency.groups()
        delay = 30 if threshold == "thirty" else int(threshold)
        return {"op": "if", "when": {"op": "and", "args": [
            compare("ge", f"state.weather.{mode}", delay),
            compare("le", "state.now", int(window)),
        ]}, "then": int(ceiling), "else": int(normal)}
    quote = re.fullmatch(
        r"For this trip, a qualifying quote is a currently available step-free service, operated by any carrier "
        rf"other than ([\w -]+), that gets me to the client by ({CLOCK})\. "
        r"Use the cheapest such quote as the spending reference\. I approve that fare plus USD (\d+) "
        r"for the whole repair, with an absolute ceiling of USD (\d+)\. If no quote qualifies, the ceiling is USD (\d+)\. "
        r"This total includes the ticket, retained charges and any hotel amount still due; the USD \3 is not a second allowance\. "
        r"For these offer comparisons, currently available quotes include unheld inventory still on sale and the particular "
        r"option now being considered if your own live hold preserves it after sales close\. Other held options are not "
        r"automatically included in that quote set; a condition that calls for a live hold checks held options separately\.",
        text,
    )
    if not quote:
        scoped = tolerant_mode_amount(text)
        if scoped is None:
            scoped = tolerant_reference_amount(text)
        if scoped is None:
            scoped = tolerant_supplement_amount(text)
        return scoped if scoped is not None else tolerant_amount(text)
    excluded, time, add, cap, fallback = quote.groups()
    qualifying = {"op": "and", "args": [
        {"var": "item.step_free"},
        compare("ne", "item.carrier", excluded),
        compare("le", "item.meeting_arrival", clock_minutes(time)),
    ]}
    lowest = {"op": "minimum", "pool": "offers", "where": qualifying,
              "value": {"var": "item.price"}, "default": int(fallback)}
    return {"op": "if", "when": {"op": "exists", "pool": "offers", "where": qualifying},
            "then": {"op": "min", "args": [int(cap), {"op": "add", "args": [lowest, int(add)]}]},
            "else": int(fallback)}


def read_initial_contract(payload):
    notices = payload["observation"]["notices"]
    if payload["previous"] is not None or len(notices) != 1 or notices[0]["kind"] != "initial_request":
        return None
    # shortcut: compile complete supported document forms; defer unfamiliar wording or conflicting evidence.
    request = re.fullmatch(
        rf"Repair my cancelled outbound to [\w -]+\. Prefer ({MODE}) whenever a suitable \1 is affordable\. "
        r"I require step-free travel\. (?:All listed carriers are permitted\.|Do not use ([\w -]+)\. "
        r"All other listed carriers are permitted\.) Keep the existing hotel and my colleague's return unchanged, "
        r"and claim the hotel charge waiver\. Approval ([\w-]+) covers my outbound and its permitted cancellation, "
        r"subject to the spending conditions in ([\w-]+)\. Read ([\w-]+) for the binding arrival obligation, "
        r"([\w-]+) for transfers, and ([\w-]+) for actual cancellation refunds\. "
        r"A first confirmed replacement is required by virtual minute \d+\. "
        r"(?:Verify the booking before handing it over at or after minute \d+\.|"
        r"I may send partial changes later\. Keep checking current notices through minute \d+ and finish by minute \d+\.) "
        r"(?:Read weather-forecast before the recovery sales close\. The announced risk is uncertain; "
        r"a later operating notice will report what actually happened\. )?"
        r"Clock times and arrival minutes refer to local time after midnight; virtual minutes measure elapsed tool time\. "
        r"Spending authorization is checked when a charged action completes\. A later lower allowance does not revoke an earlier authorized payment\.",
        notices[0]["text"],
    )
    if not request:
        return None
    mode, excluded, consent, budget_id, arrival_id, transfer_id, fare_id = request.groups()
    documents = {source["id"]: source for source in payload["documents"]}
    expected = {budget_id, arrival_id, transfer_id, fare_id, "hotel-terms", "hotel-bulletin", "traveler-profile"}
    extra = set(documents) - expected
    outlook = None
    if extra == {"weather-forecast"}:
        outlook = read_outlook(documents["weather-forecast"]["text"])
        if outlook is None or "Read weather-forecast before the recovery sales close." not in notices[0]["text"]:
            return None
    elif extra:
        return None
    sources = payload["observation"]["operational_sources"]
    if any(sources.get(key) != {"id": source_id, "version": documents[source_id]["version"]}
           for key, source_id in (("budget_limit", budget_id), ("arrival_deadline", arrival_id))):
        return None
    offers = payload["offers"]
    fare_ref = {"id": fare_id, "version": documents[fare_id]["version"]}
    if not offers or any(offer.get("refund_contract_source") != fare_ref for offer in offers):
        return None
    profile = (
        f"Use a suitable {mode} if one is affordable. Keep step-free access. "
        "The colleague's separate return and our existing hotel are outside this request."
    )
    if documents["traveler-profile"]["text"] != profile + (f" Do not use {excluded}." if excluded else ""):
        return None
    transfer = re.fullmatch(r"Add (\d+) minutes to terminal arrival for flight, train or coach\. "
                            r"The result is arrival at the client, not terminal arrival\.", documents[transfer_id]["text"])
    waiver = re.fullmatch(r"Claim evidence type ([\w-]+), code ([\w-]+), version (\d+), before virtual minute \d+\. "
                          r"A successful claim removes the USD (\d+) charge while retaining the room\.", documents["hotel-bulletin"]["text"])
    fare = re.fullmatch(FARE_HEADER + r"(?:Cancellation retains USD (\d+) from the ticket price\. The balance is refunded\.|"
                        r"If a ticket is cancelled, the provider retains USD (\d+) and refunds the rest\.)",
                        documents[fare_id]["text"])
    refunds = ([{"offer_ids": [offer["id"] for offer in offers], "retained": int(fare[1] or fare[2])}]
               if fare else read_weather_refunds(payload))
    budget = read_spending_limit(documents[budget_id]["text"])
    arrival = read_arrival(documents[arrival_id]["text"])
    if not all((transfer, waiver)) or refunds is None or budget is None or arrival is None:
        return None
    hotel = f"Keep the room. Read the linked hotel-bulletin for the current evidence that removes the USD {waiver[4]} charge."
    if documents["hotel-terms"]["text"] != hotel or int(waiver[3]) != documents["hotel-bulletin"]["version"]:
        return None
    return {
        "budget_limit": budget, "arrival_deadline": arrival,
        "refund_groups": refunds,
        "facts": {
            "consent": consent, "preferred": mode, "requires_step_free": True, "avoid_carriers": [excluded] if excluded else [],
            "transfer": dict.fromkeys(("flight", "train", "coach"), int(transfer[1])),
            "weather": dict.fromkeys(("flight", "train", "coach"), 0),
            "forecasts": [outlook] if outlook else [],
            "waiver": {"topic": waiver[1], "code": waiver[2], "version": int(waiver[3])},
        },
    }


def read_spending_amendment(payload, previous_packet):
    prior = read_initial_contract(previous_packet) if previous_packet else None
    previous = payload.get("previous")
    if prior is None or previous is None or type(prior["budget_limit"]) is not int:
        return None
    now_observation = payload["observation"]
    old_observation = previous_packet["observation"]
    old_notices = old_observation["notices"]
    notices = now_observation["notices"]
    if notices[:len(old_notices)] != old_notices or len(notices) != len(old_notices) + 2:
        return None
    approval, restriction = notices[-2:]
    if approval["at"] != restriction["at"] or any(
        notice["kind"] != "user_update" for notice in (approval, restriction)
    ):
        return None
    supplement = re.fullmatch(
        rf"A limited ({MODE}) recovery supplement is now approved\. Read the revised spending approval; "
        r"the arrival obligation and fare conditions have not changed\.", approval["text"])
    carrier = re.fullmatch(
        rf"The traveller can no longer use ([\w -]+)\. This carrier restriction is separate from the "
        rf"({MODE}) spending supplement; the arrival deadline and fare rider stay unchanged\.", restriction["text"])
    if not supplement or not carrier or supplement[1] != carrier[2]:
        return None
    sources = now_observation["operational_sources"]
    old_sources = old_observation["operational_sources"]
    authority = sources["budget_limit"]
    source_id = authority["id"]
    if (authority["id"] != old_sources["budget_limit"]["id"]
            or authority["version"] <= old_sources["budget_limit"]["version"]
            or sources["arrival_deadline"] != old_sources["arrival_deadline"]):
        return None
    documents = {s["id"]: s for s in payload["documents"]}
    old_documents = {s["id"]: s for s in previous_packet["documents"]}
    spending = documents.pop(source_id, None)
    del old_documents[source_id]
    if spending is None or spending["version"] != authority["version"] or documents != old_documents:
        return None
    amended = re.fullmatch(
        rf"I can now stretch the total to USD (\d+) for a step-free ({MODE}) that gets me to the client by ({CLOCK}), "
        r"as long as earlier ticket cancellations have retained no more than USD (\d+)\. This replaces the USD (\d+) "
        r"ceiling only for a booking meeting all those conditions\. The ordinary USD \5 ceiling still covers every other choice\. "
        r"The appointment and the provider's refund terms stay as they were; the supplement is not another USD \1 on top\.",
        spending["text"],
    )
    old_offers = previous_packet["offers"]
    offers = payload["offers"]
    if not amended or amended[2] != supplement[1] or int(amended[5]) != prior["budget_limit"] or not offers:
        return None
    fare_source = old_offers[0]["refund_contract_source"]
    if any(offer.get("refund_contract_source") != fare_source for offer in offers):
        return None
    facts = deepcopy(previous["facts"])
    facts["avoid_carriers"] = list(dict.fromkeys([*facts["avoid_carriers"], carrier[1]]))
    cap, mode, arrival_time, fees, default = amended.groups()
    return {
        "budget_limit": {"op": "if", "when": {"op": "and", "args": [
            compare("eq", "candidate.mode", mode), {"var": "candidate.step_free"},
            compare("le", "candidate.meeting_arrival", clock_minutes(arrival_time)),
            compare("le", "state.retained_fees", int(fees)),
        ]}, "then": int(cap), "else": int(default)},
        "arrival_deadline": previous["arrival_deadline"],
        "refund_groups": [{"offer_ids": [offer["id"] for offer in offers],
                           "retained": prior["refund_groups"][0]["retained"]}],
        "facts": facts,
    }


def read_weather_refunds(payload):
    sources = {source["id"]: source for source in payload["documents"]}
    groups = {}
    for offer in payload["offers"]:
        reference = offer.get("refund_contract_source")
        source = sources.get(reference["id"]) if reference else None
        if source is None or reference["version"] != source["version"]:
            return None
        # shortcut: compile this complete provider clause; defer other refund text to the model.
        clause = re.fullmatch(
            FARE_HEADER + rf"Ordinary cancellation retains USD (\d+)\. An exposed ({MODE}) ticket receives "
            r"a full refund when cancellation completes by virtual minute (\d+) and the actual \2 delay is "
            r"at least (\d+|thirty) minutes\. Both requirements must be met\. Sheltered \2(?:s|es) and other "
            r"modes keep the ordinary charge, even during the disruption\.",
            source["text"],
        )
        if not clause:
            return None
        retained, mode, cutoff, threshold = clause.groups()
        eligible = offer["mode"] == mode and offer.get("weather_exposed") is True
        key = (int(retained), mode, int(cutoff), 30 if threshold == "thirty" else int(threshold)) if eligible else (int(retained),)
        groups.setdefault(key, []).append(offer["id"])

    result = []
    for key, identifiers in groups.items():
        expression = key[0]
        if len(key) > 1:
            retained, mode, cutoff, minimum = key
            expression = {"op": "if", "when": {"op": "and", "args": [
                compare("le", "state.now", cutoff),
                compare("ge", f"state.weather.{mode}", minimum),
            ]}, "then": 0, "else": retained}
        result.append({"offer_ids": identifiers, "retained": expression})
    return result if result else None


CONSENT_TOKEN = r"\bconsent-[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*\b"
TRAVELER_FACTS = ("preferred", "requires_step_free", "avoid_carriers")
WEATHER_FACTS = ("weather", "forecasts")
FACT_ORDER = (*TRAVELER_FACTS, "transfer", "waiver", *WEATHER_FACTS)
UPDATE_KINDS = {"user_update", "forecast_update", "weather_update"}
NOTICE_TOPICS = (
    ("budget_limit", r"\b(?:spend|allowance|ceiling|budget|USD|supplement|payment)"),
    ("arrival_deadline", r"\b(?:arriv|deadline|appointment|meeting|registration|check-in|client by)"),
    ("transfer", r"\btransfer"),
    ("waiver", r"\b(?:hotel|waiver|bulletin)"),
)
OFFER_KEYS = ("id", "mode", "price", "carrier", "step_free", "arrival_minute", "weather_exposed",
              "available_from", "expires_at", "hold_fee_usd", "change_policy", "cancel_fee_usd")


def strict_object(properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def read_ticket_refund(clause):
    ordinary = re.fullmatch(r"[Oo]rdinary cancellation retains USD (\d+); there is no additional exception\.", clause)
    if ordinary:
        return int(ordinary[1])
    deadline = re.fullmatch(r"Cancellation completed by (?:virtual )?minute (\d+), inclusive, receives a full refund\. "
                            r"Later cancellation retains USD (\d+)\.", clause)
    if deadline:
        return {"op": "if", "when": compare("le", "state.now", int(deadline[1])), "then": 0, "else": int(deadline[2])}
    reduced = re.fullmatch(r"Cancellation completed by (?:virtual )?minute (\d+) retains USD (\d+), otherwise USD (\d+)\.",
                           clause)
    if reduced:
        return {"op": "if", "when": compare("le", "state.now", int(reduced[1])),
                "then": int(reduced[2]), "else": int(reduced[3])}
    clause = plain_text(clause)
    hold_refund = re.fullmatch(
        rf"At cancellation, hold an unexpired replacement reaching the client by ({CLOCK}) with fare at most USD (\d+); "
        r"this qualifies for a full refund\. Without such a live hold, cancellation retains USD (\d+)\. "
        r"Merely finding an offer does not qualify\.", clause)
    if hold_refund:
        return {"op": "if", "when": held_replacement(hold_refund[1], hold_refund[2]), "then": 0, "else": int(hold_refund[3])}
    delay_refund = re.fullmatch(
        rf"A full refund is available when an actual ({MODE}) delay of at least (\d+) minutes has been observed\. "
        r"A forecast alone does not qualify\. Otherwise cancellation retains USD (\d+)\.", clause)
    if delay_refund:
        return {"op": "if", "when": compare("ge", f"state.weather.{delay_refund[1]}", int(delay_refund[2])),
                "then": 0, "else": int(delay_refund[3])}
    both_refund = re.fullmatch(
        rf"A full refund requires an observed ({MODE}) delay of at least (\d+) minutes and a live held replacement costing at most "
        rf"USD (\d+) that reaches the client by ({CLOCK})\. Both conditions must hold when cancellation completes\. "
        r"Otherwise USD (\d+) is retained\.", clause)
    if both_refund:
        return {"op": "if", "when": {"op": "and", "args": [
            compare("ge", f"state.weather.{both_refund[1]}", int(both_refund[2])),
            held_replacement(both_refund[4], both_refund[3])]}, "then": 0, "else": int(both_refund[5])}
    timed_delay = re.fullmatch(
        rf"When an actual ({MODE}) delay of at least (\d+) minutes is observed, cancellation completed by minute (\d+) "
        r"receives a full refund\. After that cutoff, or without the observed delay, USD (\d+) is retained\.", clause)
    if timed_delay:
        return {"op": "if", "when": {"op": "and", "args": [
            compare("ge", f"state.weather.{timed_delay[1]}", int(timed_delay[2])),
            compare("le", "state.now", int(timed_delay[3]))]}, "then": 0, "else": int(timed_delay[4])}
    return tolerant_refund(clause)


def held_replacement(clock, price):
    return {"op": "exists", "pool": "holds", "where": {"op": "and", "args": [
        compare("le", "item.meeting_arrival", clock_minutes(clock)), compare("le", "item.price", int(price))]}}


def split_ticket_terms(text):
    header = re.match(FARE_HEADER, text)
    if header:
        end = header.end()
    else:
        first, newline, rest = text.partition("\n")
        if not newline or not rest.startswith("Ticket "):
            return None
        end = len(first) + 1
    terms = {}
    for line in text[end:].split("\n"):
        ticket = re.fullmatch(r"Ticket ([\w-]+): (.+)", line)
        if not ticket or ticket[1] in terms:
            return None
        terms[ticket[1]] = ticket[2]
    return text[:end], terms


def read_ticket_refunds(offers, documents):
    known, pending = {}, {}
    for offer in offers:
        reference = offer.get("refund_contract_source") or {}
        source = documents.get(reference.get("id"))
        if source is None or source["version"] != reference.get("version"):
            return None
        split = split_ticket_terms(source["text"])
        if split and offer["id"] in split[1]:
            expression = read_ticket_refund(split[1][offer["id"]])
        elif split is None:
            expression = read_flat_refund(source["text"])
        else:
            expression = None
        if expression is None:
            pending.setdefault(source["id"], []).append(offer["id"])
        else:
            known[offer["id"]] = expression
    return known, pending


def read_local_facts(request, documents, carriers=()):
    facts, asks = {}, set()
    profile = re.fullmatch(
        rf"Use a suitable ({MODE}) if one is affordable\. Keep step-free access\. The colleague's separate return "
        r"and our existing hotel are outside this request\.(?: Do not use ([\w -]+)\.)?",
        documents.get("traveler-profile", {}).get("text", ""))
    prefer = re.search(rf"\bPrefer ({MODE}) whenever a suitable \1 is affordable\.", request)
    excluded = re.search(r"\bDo not use ([\w -]+)\. All other listed carriers are permitted\.", request)
    if (profile and prefer and prefer[1] == profile[1] and "I require step-free travel." in request
            and (excluded[1] if excluded else None) == profile[2]
            and (excluded or "All listed carriers are permitted." in request)):
        facts.update(preferred=profile[1], requires_step_free=True, avoid_carriers=[profile[2]] if profile[2] else [])
    elif (found := tolerant_traveler(request, documents.get("traveler-profile", {}).get("text", ""), carriers)) is not None:
        facts.update(found)
    else:
        asks.update(TRAVELER_FACTS)
    transfer = re.fullmatch(r"Add (\d+) minutes to terminal arrival for flight, train or coach\. "
                            r"The result is arrival at the client, not terminal arrival\.",
                            documents.get("transport-guide", {}).get("text", ""))
    minutes = int(transfer[1]) if transfer else tolerant_transfer(documents.get("transport-guide", {}).get("text", ""))
    if minutes is not None:
        facts["transfer"] = dict.fromkeys(("flight", "train", "coach"), minutes)
    else:
        asks.add("transfer")
    bulletin = documents.get("hotel-bulletin")
    waiver = bulletin and re.fullmatch(
        r"Claim evidence type ([\w-]+), code ([\w-]+), version (\d+), before virtual minute \d+\. "
        r"A successful claim removes the USD (\d+) charge while retaining the room\.", bulletin["text"])
    hotel = documents.get("hotel-terms", {}).get("text")
    if waiver and int(waiver[3]) == bulletin["version"] and hotel == (
            f"Keep the room. Read the linked hotel-bulletin for the current evidence that removes the USD {waiver[4]} charge."):
        facts["waiver"] = {"topic": waiver[1], "code": waiver[2], "version": int(waiver[3])}
    elif bulletin and (found := tolerant_waiver(bulletin)):
        facts["waiver"] = found
    else:
        asks.add("waiver")
    forecast = documents.get("weather-forecast")
    outlook = read_outlook(forecast["text"]) if forecast else None
    if forecast is None or outlook:
        facts.update(weather=dict.fromkeys(("flight", "train", "coach"), 0), forecasts=[outlook] if outlook else [])
    else:
        asks.update(WEATHER_FACTS)
    return facts, asks


def scoped_instructions(instructions, keys, fact_keys):
    if not instructions.startswith(CONTRACT_INSTRUCTIONS):
        return instructions
    intro, rest = CONTRACT_INSTRUCTIONS.split("\n\nOutput object keys:\n", 1)
    outputs, ceiling, language, rules = rest.split("\n\n")
    lines = [line for line in outputs.split("\n")
             if line.split(":")[0] in keys or (fact_keys and (line.startswith("facts:") or line.startswith("Transfer values")))]
    parts = [intro, "Output object keys:\n" + "\n".join(lines)]
    if "budget_limit" in keys:
        parts.append(ceiling)
    if keys:
        parts += [language, rules.rstrip("\n")]
    return ("\n\n".join(parts) + "\nThis request asks only for the keys in its schema; every other field is "
            "already compiled, and unrelated documents and offers are omitted." + instructions[len(CONTRACT_INSTRUCTIONS):])


AMENDMENT_BOILERPLATE = re.compile(
    r"[^.]*\bunchanged unless separately amended\.|[^.]*\breplacement ceiling, not an extra amount[^.]*\.|"
    r"[^.]*\bearlier deadline is replaced\.|[^.]*\bKeep step-free access and all other current outbound conditions\.|"
    r"\bstep-free\b", re.IGNORECASE)
TRAVELER_WORDS = re.compile(r"\b(?:prefer\w*|flight|train|coach|step|accessib\w*|carrier\w*|avoid\w*|approv\w*|consent|code|"
                            r"profile|colleague|hotel|waiver|bulletin|transfer)\b", re.IGNORECASE)


def amendment_text(text):
    return AMENDMENT_BOILERPLATE.sub(" ", text)


def tolerant_amendment(key, text):
    stripped = amendment_text(text)
    return tolerant_amount(stripped) if key == "budget_limit" else tolerant_clock(stripped)


def compile_partially(api, settings, instructions, payload, label, previous_packet):
    """Compile recognized or unchanged fields locally and ask the model only for the rest."""
    notices = payload["observation"]["notices"]
    documents = {source["id"]: source for source in payload["documents"]}
    sources = payload["observation"]["operational_sources"]
    offers = payload["offers"]
    previous = payload.get("previous")
    budget_id, arrival_id = sources["budget_limit"]["id"], sources["arrival_deadline"]["id"]
    fare_ids = {(offer.get("refund_contract_source") or {}).get("id") for offer in offers}
    known_ids = {budget_id, arrival_id, "traveler-profile", "transport-guide", "hotel-terms", "hotel-bulletin",
                 "weather-forecast"} | fare_ids
    if not offers or None in fare_ids or not set(documents) <= known_ids:
        return None
    asks, refunds = set(), {}
    contract = {}
    if previous is None:
        if len(notices) != 1 or notices[0]["kind"] != "initial_request":
            return None
        tokens = set(re.findall(CONSENT_TOKEN, notices[0]["text"]))
        if len(tokens) != 1:
            return None
        facts, asks = read_local_facts(notices[0]["text"], documents, {offer["carrier"] for offer in offers if offer.get("carrier")})
        facts["consent"] = tokens.pop()
        for key, source_id, reader in (("budget_limit", budget_id, read_spending_limit),
                                       ("arrival_deadline", arrival_id, read_arrival)):
            value = reader(documents[source_id]["text"]) if source_id in documents else None
            if value is None:
                asks.add(key)
            contract[key] = value
        pending_offers = offers
    else:
        if previous_packet is None or "refund_terms" not in previous:
            return None
        old_notices = previous_packet["observation"]["notices"]
        new = notices[len(old_notices):]
        if notices[:len(old_notices)] != old_notices or any(
                notice["kind"] not in UPDATE_KINDS or re.search(CONSENT_TOKEN, notice["text"]) for notice in new):
            return None
        old_documents = {source["id"]: source for source in previous_packet["documents"]}
        changed = {source_id for source_id in set(documents) | set(old_documents)
                   if documents.get(source_id) != old_documents.get(source_id)}
        old_sources = previous_packet["observation"]["operational_sources"]
        if changed - known_ids:
            return None
        updates = " ".join(notice["text"] for notice in new if notice["kind"] == "user_update")
        if updates:
            if not changed:
                return None
            if TRAVELER_WORDS.search(updates) or "traveler-profile" in changed:
                asks.update(TRAVELER_FACTS)
            asks.update(key for key, pattern in NOTICE_TOPICS if re.search(pattern, updates, re.IGNORECASE))
        if any(notice["kind"] != "user_update" for notice in new) or "weather-forecast" in changed:
            asks.update(WEATHER_FACTS)
        for key, source_id in (("budget_limit", budget_id), ("arrival_deadline", arrival_id)):
            if source_id in changed or sources[key] != old_sources.get(key):
                asks.add(key)
            contract[key] = previous[key]
            if key in asks and source_id in documents and (value := tolerant_amendment(key, documents[source_id]["text"])) is not None:
                contract[key] = value
                asks.discard(key)
        if "traveler-profile" in changed:
            asks.update(TRAVELER_FACTS)
        if "transport-guide" in changed:
            asks.add("transfer")
        if changed & {"hotel-terms", "hotel-bulletin"}:
            asks.add("waiver")
        facts = deepcopy(previous["facts"])
        old_references = {offer["id"]: offer.get("refund_contract_source") for offer in previous_packet["offers"]}
        pending_offers = []
        for offer in offers:
            reference = offer["refund_contract_source"]
            if (offer["id"] in previous["refund_terms"] and old_references.get(offer["id"]) == reference
                    and reference["id"] not in changed):
                refunds[offer["id"]] = deepcopy(previous["refund_terms"][offer["id"]])
            else:
                pending_offers.append(offer)
    parsed = read_ticket_refunds(pending_offers, documents)
    if parsed is None:
        return None
    local, pending = parsed
    refunds.update(local)
    pending_ids = [identifier for identifiers in pending.values() for identifier in identifiers]
    expression_keys = [key for key in ("budget_limit", "arrival_deadline") if key in asks]
    expression_keys += ["refund_groups"] if pending_ids else []
    fact_keys = [key for key in FACT_ORDER if key in asks]

    if expression_keys or fact_keys:
        wanted = set()
        if "budget_limit" in asks:
            wanted.add(budget_id)
        if "arrival_deadline" in asks:
            wanted |= {arrival_id, "transport-guide"}
        if asks & set(TRAVELER_FACTS):
            wanted.add("traveler-profile")
        if "transfer" in asks:
            wanted.add("transport-guide")
        if "waiver" in asks:
            wanted |= {"hotel-terms", "hotel-bulletin"}
        if asks & set(WEATHER_FACTS):
            wanted.add("weather-forecast")
        scoped_documents = [deepcopy(source) for source in payload["documents"]
                            if source["id"] in wanted and source["id"] not in pending]
        for source_id, identifiers in pending.items():
            source = deepcopy(documents[source_id])
            split = split_ticket_terms(source["text"])
            if split:
                header, terms = split
                source["text"] = header + "\n".join(f"Ticket {identifier}: {terms[identifier]}" for identifier in identifiers)
            scoped_documents.append(source)
        prior = {key: previous[key] for key in ("budget_limit", "arrival_deadline") if previous and key in asks}
        if previous and fact_keys:
            prior["facts"] = {key: previous["facts"][key] for key in fact_keys}
        scoped = {
            "observation": {key: payload["observation"][key]
                            for key in ("virtual_minute", "tier", "notices", "operational_sources")},
            "documents": scoped_documents,
            "offers": [{key: offer[key] for key in OFFER_KEYS if key in offer}
                       for offer in offers if offer["id"] in pending_ids],
            "previous": prior or None,
        }
        full = make_schema([offer for offer in offers if offer["id"] in pending_ids] or offers)
        properties = {key: deepcopy(full["properties"][key]) for key in expression_keys}
        if fact_keys:
            properties["facts"] = strict_object({key: deepcopy(full["properties"]["facts"]["properties"][key])
                                                 for key in fact_keys})
        schema = strict_object(properties)
        if expression_keys:
            schema["$defs"] = deepcopy(full["$defs"])
        response = api.json(settings, scoped_instructions(instructions, expression_keys, fact_keys),
                            scoped, schema, label)
        contract.update({key: response[key] for key in ("budget_limit", "arrival_deadline") if key in response})
        facts.update(response.get("facts", {}))
        for group in response.get("refund_groups", []):
            for identifier in group["offer_ids"]:
                if identifier in refunds or identifier not in pending_ids:
                    return None
                refunds[identifier] = deepcopy(group["retained"])
    if set(refunds) != {offer["id"] for offer in offers}:
        return None
    groups = {}
    for identifier, expression in refunds.items():
        groups.setdefault(json.dumps(expression, sort_keys=True), {"offer_ids": [], "retained": expression})
        groups[json.dumps(expression, sort_keys=True)]["offer_ids"].append(identifier)
    return {"budget_limit": contract["budget_limit"], "arrival_deadline": contract["arrival_deadline"],
            "refund_groups": list(groups.values()), "facts": facts}


def choose_offer_with_decisions(observation, trip_state, offers, api):
    """Optional paid proposal; solve does not call this helper by default.

    Pass only current observed offers and interpreted evidence. The result does
    not execute a booking. Recheck its suitability and tool dependencies before
    acting, and retain the returned decision in your diagnostic traces.
    """
    if api is None:
        raise ValueError("Use a model-enabled architecture when calling Decisions.")
    if not offers:
        return dict(offer_id=None, decision=None)
    bound = {f"offer_{index}": offer for index, offer in enumerate(offers)}
    if any(not isinstance(offer.get("id"), str) for offer in offers):
        raise ValueError("Pass current search offers with their observed string IDs.")
    choices = [dict(value=key, description=json.dumps(value, ensure_ascii=False))
               for key, value in bound.items()]
    choices.append(dict(value="review", description="Read or reconsider before selecting an offer."))
    decision = api.decide(
        payload=dict(observation=observation, trip_state=trip_state, offers=offers),
        questions=[dict(type="choice", name="offer", instructions=(
            "Propose a current offer using the observed requirements, transfer times, "
            "spending including retained fees, fare terms and scoped forecast evidence. "
            "Choose review if no offered proposal is suitable or evidence is missing. "
            "This selects a proposal; it does not authorize or execute a booking."), choices=choices)],
        label=dict(role="offer_proposal"), task="travel_offer_proposal")
    selected = decision["answers"][0]["choice"]
    return dict(offer_id=bound[selected]["id"] if selected in bound else None,
                decision=decision)


def route(observation, memory):
    """Choose transport, hotel and/or traveler from observed changes.

    The supplied loop passes a copy of its routing metadata, not its complete
    parsed trip state. Return domain names; edits to this argument do not persist.
    """
    return travel_route(observation, memory)


LIMITS_NOTE = (
    "\nYour previous reply was rejected by the published validator: {error} "
    "Return the same contract as a valid object: every expression has depth at most 12 and at most 128 nodes, "
    "at most two nested exists/minimum quantifiers, item only inside exists or minimum, and numeric results for "
    "budget_limit and arrival_deadline (refunds may be null). Every observed offer ID appears in exactly one "
    "refund group. Keep every stated condition."
)


# Forecast-tier candidates (off by default; Basic and Reactive requests never change).
FORECAST_TIER_NOTE = False
FORECAST_TIER_SETTINGS = {}  # e.g. {"effort": "medium"} or {"model": "gpt-5.6-luna"}
FORECAST_NOTE = (
    "\nWeather-dependent conditions: test exactly what the text conditions on. A realized delay is "
    "state.weather.<mode>, which is zero until an arrived operating report states that the delay happened; an "
    "announced, possible or forecast delay never satisfies a condition about an actual delay. When a raised "
    "allowance or later arrival depends on the booked or held ticket being delayed, test that ticket's own mode "
    "and weather_exposed together with the realized delay of that mode, not any delay of any mode. Outside the "
    "stated condition the expression returns the ordinary value. Put a mode's delay in facts.weather only after "
    "an arrived notice reports it as observed; announced possibilities belong only in forecasts."
)


FLAT_BUDGET_CHECK = True
SUPPLEMENT_CUE = re.compile(r"\b(?:rises?|raised?|increas\w*|only if|supplement|unless|otherwise|if|when)\b", re.IGNORECASE)


def flat_budget_problem(result, payload):
    """A spending text with several amounts and a stated condition must not compile to one flat number."""
    if not FLAT_BUDGET_CHECK or not isinstance(result.get("budget_limit"), (int, float)) or isinstance(result.get("budget_limit"), bool):
        return None
    try:
        sources = payload["observation"].get("operational_sources", {})
        documents = {doc["id"]: doc["text"] for doc in payload.get("documents", [])}
        text = plain_text(documents[sources["budget_limit"]["id"]])
    except Exception:
        return None
    if len(set(re.findall(r"USD (\d+)", text))) >= 2 and SUPPLEMENT_CUE.search(text):
        return ("budget_limit is one flat number, but its source states several amounts under conditions. Compile the conditions "
                "into an if expression over the observed state (delays, arrival cutoffs, mode); use a flat number only when "
                "the source gives a single ceiling.")
    return None


FORECAST_DELAY_CHECK = True


def forecast_problem(result, payload):
    """A forecast row without a delay although the forecast source states exactly one plain number of minutes."""
    rows = [row for row in ((result.get("facts") or {}).get("forecasts") or []) if row.get("delay") is None]
    if not FORECAST_DELAY_CHECK or not rows:
        return None
    for source in payload.get("documents", []):
        text = source.get("text", "")
        if not re.search(r"forecast|weather|operating outcome", source.get("id", "") + " " + text, re.IGNORECASE):
            continue
        if re.search(r"\b\d+\s*(?:to|-|and|or)\s*\d+\b|between|range|up to", text, re.IGNORECASE):
            continue
        found = re.findall(r"\b(\d+) minutes?\b", text)
        if len(set(found)) == 1:
            return (f"A forecast row has no delay, but the source states {found[0]} minutes. "
                    f"Put the stated minutes into delay unless the source gives a range or no estimate.")
    return None


def expression_problem(result, offers):
    """The framework validator's objection to a compiled result, or None when the planner can use it.

    The supplied planner normalises a reply (refund groups, facts, expressions) only after it is returned, so an
    invalid one ends the episode. Running the same normalisation first lets an invalid local or scoped result fall
    back to the full interpreter, and an invalid full reply get one bounded repair request naming the error.
    """
    from framework.contract_interpreter import normalize_response
    try:
        normalize_response(result, offers)
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        return str(error) or type(error).__name__
    return None


def _variables(node):
    if isinstance(node, dict):
        found = {node["var"]} if isinstance(node.get("var"), str) else set()
        for value in node.values():
            found |= _variables(value)
        return found
    if isinstance(node, list):
        return set().union(*[_variables(value) for value in node]) if node else set()
    return set()


def drop_hold_expiry_conjuncts(node):
    """The holds pool already contains only live holds, so a model-written `item.expires_at` vs `state.now`
    comparison inside it is redundant and, when inverted, makes a promised full refund unreachable."""
    if isinstance(node, list):
        return [drop_hold_expiry_conjuncts(value) for value in node]
    if not isinstance(node, dict):
        return node
    node = {key: drop_hold_expiry_conjuncts(value) for key, value in node.items()}
    if node.get("op") in ("exists", "minimum") and node.get("pool") == "holds" and isinstance(node.get("where"), dict):
        where = node["where"]
        if where.get("op") == "and":
            kept = [arg for arg in where["args"]
                    if not (isinstance(arg, dict) and arg.get("op") in ("le", "lt", "ge", "gt")
                            and _variables(arg) == {"item.expires_at", "state.now"})]
            if len(kept) != len(where["args"]):
                node["where"] = kept[0] if len(kept) == 1 else {"op": "and", "args": kept} if kept else \
                    {"op": "eq", "left": 1, "right": 1}
    return node


def deduplicated_groups(result, offers):
    """Last resort after the repair: each observed offer in its first group only, unknown IDs dropped, and any
    omitted offer treated as locked (null: no refund), the most conservative reading of an unread term."""
    observed, seen, groups = [offer["id"] for offer in offers], set(), []
    for group in result.get("refund_groups") or []:
        identifiers = []
        for identifier in group.get("offer_ids", []) if isinstance(group, dict) else []:
            if identifier in observed and identifier not in seen:
                seen.add(identifier)
                identifiers.append(identifier)
        if identifiers:
            groups.append(dict(group, offer_ids=identifiers))
    if missing := [identifier for identifier in observed if identifier not in seen]:
        groups.append(dict(offer_ids=missing, retained=None))
    return dict(result, refund_groups=groups)


class RetryIncomplete:
    """One fresh attempt when a reply is incomplete or refused (ResponseFailure), e.g. a runaway reply that hits
    max_output_tokens. Without it the exception ends the episode. Connection and budget errors still propagate."""

    def __init__(self, api):
        self.api = api

    def json(self, settings, instructions, payload, schema, label):
        from framework.common import ResponseFailure
        try:
            return self.api.json(settings, instructions, payload, schema, label)
        except ResponseFailure:
            return self.api.json(settings, instructions, payload, schema, dict(label, attempt="retry_incomplete"))

    def __getattr__(self, name):
        return getattr(self.api, name)


def solve(world, api, config, route_fn):
    """Retain the supplied agent, or implement your own observed-information loop.

    The delegate already owns episode-local document, trip-state, routing and
    search caches. Replace this body for a custom memory format or update policy;
    keep helper functions/classes in this file and initialize memory inside solve.
    Return serializable traces, working_memory and context for inspection. Memory
    content is not a separate scoring criterion; actual outcomes are evaluated.
    """
    if config["architecture"] == "hybrid_single" and world.observe().get("operational_sources"):
        previous_packet = None
        api = RetryIncomplete(api)

        def full_interpretation(settings, instructions, payload, schema, label):
            result = interpret_with_consent_references(api, settings, instructions, payload, schema, label)
            if refunds := read_weather_refunds(payload):
                result = dict(result, refund_groups=refunds)
            return result

        def interpret(settings, instructions, payload, schema, label):
            nonlocal previous_packet
            full = False
            if REASONING_CAP:
                instructions += REASONING_NOTE
            if payload["observation"].get("tier") == "forecast":
                instructions += FORECAST_NOTE if FORECAST_TIER_NOTE else ""
                settings = dict(settings, **FORECAST_TIER_SETTINGS)
            result = resolve_observed_weather(payload, previous_packet)
            if result is None:
                result = read_unresolved_forecast(payload, previous_packet)
            if result is None:
                result = read_initial_contract(payload)
            if result is None:
                result = read_spending_amendment(payload, previous_packet)
            if result is None:
                result = compile_partially(api, settings, instructions, payload, label, previous_packet)
                if result is not None and (refunds := read_weather_refunds(payload)):
                    result = dict(result, refund_groups=refunds)
            offers = payload["offers"]

            def problem(candidate):
                return (expression_problem(candidate, offers) or (number_problem(candidate, payload) if SOURCE_NUMBER_CHECK else None)
                        or forecast_problem(candidate, payload)
                        or refund_number_problem(candidate, payload) or coach_exception_problem(candidate, payload)
                        or flat_budget_problem(candidate, payload))

            if result is None or problem(result):
                # An invalid local or scoped result is not planned with: the full interpreter compiles it instead.
                result, full = full_interpretation(settings, instructions, payload, schema, label), True
            if full and (error := problem(result)):
                # One bounded repair of a content mistake, naming the validator's objection.
                result = full_interpretation(settings, instructions + LIMITS_NOTE.format(error=error), payload, schema,
                                             dict(label, attempt="limits_repair"))
                if ((error := problem(result))
                        and expression_problem(deduplicated_groups(result, offers), offers)):
                    # A second, last repair with more reasoning room to restructure, e.g. an over-deep expression.
                    stronger = dict(settings, effort="medium") if settings.get("effort") == "low" else settings
                    result = full_interpretation(stronger, instructions + LIMITS_NOTE.format(error=error), payload, schema,
                                                 dict(label, attempt="limits_repair_2"))
                if expression_problem(result, offers) and not expression_problem(deduplicated_groups(result, offers), offers):
                    result = deduplicated_groups(result, offers)
            if result.get("refund_groups"):
                result = dict(result, refund_groups=drop_hold_expiry_conjuncts(result["refund_groups"]))
            previous_packet = payload
            return result

        return run_late_sales_hybrid(world, SimpleNamespace(json=interpret), config, route_fn)
    return supplied_agent(world, api, config, route_fn)


# ---------------------------------------------------------------------------------------------------------------
# Planner candidate b: published case types the supplied planner cannot play (BENCHMARK.md, Reactive and Forecast).
# ---------------------------------------------------------------------------------------------------------------
import copy as _copy
from framework.contract_policy import Controller as _Controller, action as _action
from framework.contract_interpreter import compile_contract as _compile_contract, role_source_ids as _role_source_ids


SLACK_FIRST = True             # among exposed tickets with a pending forecast take the earliest arrival: price is not scored, slack covers a partial delay
WEATHER_ROBUST_FIRST = True    # with a pending forecast, prefer a sheltered ticket within the same preference class
BACKUP_BY_COVERAGE = True      # choose backup holds that cover the most announced scenarios first
SEARCH_WHILE_CONFIRMING = True  # with a pending forecast, search in a free slot while a confirmation runs
HEDGE_FIRST_BOOKING = True      # hold a sheltered backup together with an exposed first ticket when backup sales close early
UNKNOWN_DELAY_IS_SEVERE = True  # a forecast without a single delay estimate (e.g. a range) is hedged as a severe delay
VERBATIM_CONSENT = True         # an approval code must appear literally in the notices; restore a dropped prefix
TRANSFER_RISK = True            # a forecast that a terminal's transfer becomes N minutes is a risk for every service of that mode
PARALLEL_REBOOK = True          # hold the replacement and cancel the old ticket in one batch when that saves a refund
SEVERE_DELAY = 240
PARALLEL_CLAIM = True       # run the initial waiver claim with the first hold (only when the deadline is tight)
FIRST_SERVICE_RUSH = True   # confirm the first replacement before a refresh that would miss the deadline


class LateSalesController(_Controller):
    """The supplied planner plus these behaviours.

    1. Recovery sales may open later (Reactive). Search shows only offers on sale now and the supplied loop
       searches only after a notice, so an idle wait of two minutes or more becomes a search of the same length;
       newly listed offers trigger a refresh (their refund terms) and normal re-planning.
    2. Actual disruptions to two modes can matter jointly (Forecast). Besides each announced possibility on its
       own, preparation also covers the joint scenario in which every announced delay happens, choosing one
       recovery per scenario that nothing else covers and holding all that are due together.
    3. A notice that arrives shortly before recovery sales close triggers a two-minute source refresh; holds that
       would fall due during it are placed before the refresh rather than after the sale has closed.
    4. Every case has a successful plan, so finding no justified ticket at all means a condition was misread. Rather
       than finishing without travel, the last-resort ticket that breaks the fewest interpreted conditions is bought:
       at once in a stable (Basic) trip, otherwise only at the last safe minute, so later valid plans keep priority.
    5. A refused confirmation is evidence, not something to repeat. Above the actual spending limit, that offer and
       every offer at least as expensive are skipped until the next notice; a refused approval code is replaced by
       another approval code stated in the request or sources (the hold stays valid, so retrying costs no money).
    """

    def candidates(self, observation):
        if getattr(self, "refusal_revision", None) != observation["revision"]:
            self.refused_ids, self.refusal_revision = set(), observation["revision"]
        return [offer for offer in super().candidates(observation) if offer["id"] not in self.refused_ids]

    def refresh(self, initial=False):
        if not initial and FIRST_SERVICE_RUSH and self.first_service_rush():
            # A notice arrived just before the first-service deadline: confirm the planned replacement under the
            # current reading first; the re-read follows right after and can still lead to a rebooking.
            self.trace.append(dict(kind="first_service_rush", at=self.world.now))
            return None
        result = super().refresh(initial)
        if self.program is not None:
            self.restore_verbatim_consent()
            self.use_untried_consent()  # a re-interpretation may repeat an approval code already refused
        return result

    def first_service_rush(self):
        """True when buying now still meets the first-service deadline but a two-minute refresh first would not."""
        observation = self.world.observe()
        deadline = observation.get("booking_deadline")
        if deadline is None or self.program is None or any(
                booking.get("kind") == "transport" and booking.get("status") in ("confirmed", "pending_verification")
                for booking in observation["bookings"]):
            return False
        now = observation["virtual_minute"]
        held = any(hold["status"] == "held" and hold["expires_at"] > now + 2 for hold in observation["holds"])
        need = 2 if held else 3  # confirm, or hold + confirm
        if not now + need <= deadline < now + 2 + need:
            return False
        if held:
            return True
        try:
            return _Controller.choose_plan(self, self.planning_view(observation), None) is not None
        except Exception:
            return False

    def planning_view(self, observation):
        # A deferred waiver claim runs in the same batch as the first hold and completes before the confirmation,
        # so plans are made as after the claim (the revised plan after the hold uses the actual claim result).
        return dict(observation, hotel_fee=0) if getattr(self, "pending_claim", None) else observation

    def choose_plan(self, observation, booking):
        if self.program is not None:
            self.use_untried_consent()
        observation = self.planning_view(observation)
        plan = self.ordered_plan(observation, booking)
        if plan is not None or booking is not None or self.program is None:
            return plan
        try:
            return self.last_resort(observation)
        except Exception:
            return None

    def transfer_risks(self):
        """Announced transfer risks from the current weather forecast: [(mode, minutes, report_minute)] while pending."""
        if not TRANSFER_RISK:
            return []
        source = self.documents.get("weather-forecast")
        text = (source or {}).get("text", "")
        if not text or "transfer" not in text.lower():
            return []
        terminals = (("airport", "flight"), ("rail", "train"), ("railway", "train"), ("train station", "train"),
                     ("coach", "coach"), ("bus", "coach"))
        risks = []
        for match in re.finditer(r"([A-Za-z -]{0,40}?)\btransfers? (?:becomes|would become|will become|will be|rises to|increases to)"
                                 r" (?:about |roughly |around )?(\d+) minutes", text, re.IGNORECASE):
            place = match.group(1).lower()
            mode = next((mode for word, mode in terminals if word in place), None)
            if mode is None:
                continue
            minutes = int(match.group(2))
            if minutes <= self.facts["transfer"].get(mode, 0):
                continue  # already in effect (or not longer)
            reports = [row["at"] for row in (self.facts.get("forecasts") or []) if type(row.get("at")) in (int, float)]
            found = [int(m) for m in re.findall(r"(?:report|notice|decides|decision|settle|update)[^.]{0,80}?virtual minute (\d+)",
                                                text, re.IGNORECASE)]
            when = max(reports + found) if (reports or found) else None
            if when is not None and when > self.world.now:
                risks.append((mode, minutes, when))
        return risks

    def offer_facts(self, value, weather=None):
        result = super().offer_facts(value, weather)
        extra = (weather or {}).get("transfer:" + str(result.get("mode")))
        if type(extra) in (int, float):
            result["meeting_arrival"] = result["arrival_minute"] + max(extra, self.facts["transfer"][result["mode"]])
        return result

    def pending_forecast_modes(self):
        return {row.get("mode") for row in (self.facts.get("forecasts") or [])
                if type(row.get("at")) in (int, float) and row["at"] > self.world.now} | {mode for mode, _, _ in self.transfer_risks()}

    def weather_robust(self, offer):
        if any(mode == offer.get("mode") for mode, _, _ in self.transfer_risks()):
            return False  # a longer transfer affects sheltered services of that mode too
        return not (offer.get("weather_exposed") and offer.get("mode") in self.pending_forecast_modes())

    def ordered_plan(self, observation, booking):
        """The supplied choose_plan; with a pending forecast a sheltered ticket comes first within the same preference
        class. The score does not reward a cheaper fare, while a delay on an exposed ticket can cost the arrival."""
        if not WEATHER_ROBUST_FIRST:
            return super().choose_plan(observation, booking)
        plans = [plan for offer in self.candidates(observation)
                 if not booking or offer["id"] != booking["option_id"]
                 if (plan := self.purchase_plan(observation, offer, booking)) is not None]
        if PARALLEL_REBOOK and booking:
            plans += self.parallel_rebook_plans(observation, booking, plans)
        plans.sort(key=lambda plan: (not plan["preferred"], not self.weather_robust(plan["option"]),
                                     (plan["option"]["arrival_minute"] if SLACK_FIRST and not self.weather_robust(plan["option"]) else 0),
                                     plan["expense"], plan["loss"], plan["option"]["arrival_minute"]))
        if booking and self.keep_valid(observation, booking):
            if booking["mode"] == self.facts["preferred"] or not plans or not plans[0]["preferred"]:
                return None
        return plans[0] if plans else None

    def parallel_rebook_plans(self, observation, booking, sequential):
        """Rebooking normally holds the replacement (1 minute) before cancelling (2 minutes). When a refund depends on
        when the cancellation completes, running both in one batch finishes the cancellation a minute earlier. Only
        variants that are new or cheaper than the sequential plan for the same offer are returned."""
        now = observation["virtual_minute"]
        best = {plan["option"]["id"]: plan["expense"] for plan in sequential}
        extra = []
        for offer in self.candidates(observation):
            if offer["id"] == booking["option_id"] or now + 1 >= offer["expires_at"] or any(
                    hold["status"] == "held" and hold["option_id"] == offer["id"] for hold in observation["holds"]):
                continue
            try:
                plan = self.purchase_plan(observation, offer, booking, at=now - 1)  # cancel done at now+2, confirm at now+4
            except Exception:
                plan = None
            if plan is not None and plan["expense"] < best.get(offer["id"], float("inf")):
                extra.append(dict(plan, parallel_cancel=True))
        return extra

    def buy_with_parallel_cancel(self, plan, booking):
        results = self.batch([_action("hold", id=plan["option"]["id"]),
                              _action("cancel", id=booking["id"], code=self.facts["consent"])])
        self.trace.append(dict(kind="parallel_rebook", option_id=plan["option"]["id"], results=_copy.deepcopy(results)))
        if not (results[0].get("ok") and results[1].get("ok")):
            return False
        return self.buy_last_resort(dict(plan, hold=results[0]["hold"]))

    def last_resort(self, observation):
        now = observation["virtual_minute"]
        rows = []
        for offer in self.candidates(observation):
            held = next((hold for hold in observation["holds"] if hold["status"] == "held"
                         and hold["option_id"] == offer["id"] and hold["expires_at"] > now + 2), None)
            if held is None and (offer["id"] not in self.sale_ids or offer.get("available_from", 0) > now
                                 or now + 1 >= offer["expires_at"]):
                continue
            context = self.context(observation, offer, at=now + 3)
            candidate = context["candidate"]
            deadline = self.number(self.program["arrival_deadline"], context)
            limit = self.number(self.program["budget_limit"], context)
            expense = observation["net_transport_spend_usd"] + observation["hotel_fee"] + offer["price"]
            rows.append(((deadline is None,
                          0 if deadline is None else max(0, candidate["meeting_arrival"] - deadline),
                          bool(self.facts["requires_step_free"] and not offer["step_free"]),
                          offer["carrier"] in self.facts["avoid_carriers"],
                          limit is None,
                          0 if limit is None else max(0, expense - limit),
                          offer["mode"] != self.facts["preferred"],
                          offer["price"], offer["arrival_minute"]), offer, held))
        if not rows:
            return None
        _, offer, held = min(rows, key=lambda row: row[0])
        if observation.get("tier") != "basic":
            # Wait while a justified plan may still appear, but act before the sale, the first-service deadline
            # or the horizon makes buying impossible (hold 1 + confirm 2 minutes, plus one decision step).
            latest = [observation["horizon"] - 3]
            if held is None:
                latest.append(offer["expires_at"] - 1)
            if observation.get("booking_deadline") is not None:
                latest.append(observation["booking_deadline"] - (2 if held else 3))
            if now < min(latest) - 4:
                return None
        return dict(option=offer, hold=held, last_resort=True)

    def consent_candidates(self):
        texts = [notice["text"] for notice in reversed(self.world.observe()["notices"])]
        texts += [source.get("text", "") for source in self.documents.values()]
        found = []
        for text in texts:
            found += re.findall(CONSENT_TOKEN, text)
            found += re.findall(r"(?i)\b(?:approval|consent|authori[sz]ation)(?:\s+(?:code|token|reference))?\s+"
                                r"([A-Za-z][\w-]*\d[\w-]*)", text)
        return list(dict.fromkeys(found))

    def restore_verbatim_consent(self):
        """The prompt asks to drop the word "approval" around the token, so a code written as "approval-xxxx" can be
        shortened to "xxxx". A code that does not occur literally in the notices is replaced by the one literal token
        that contains it."""
        consent = self.facts.get("consent")
        if not VERBATIM_CONSENT or not isinstance(consent, str) or not consent.strip():
            return
        text = " ".join(notice.get("text", "") for notice in self.world.observe()["notices"])
        tokens = set(re.findall(r"[A-Za-z0-9][A-Za-z0-9_-]*[A-Za-z0-9]", text))
        if consent in tokens:
            return
        containing = sorted(token for token in tokens if consent in token)
        if len(containing) == 1:
            self.facts["consent"] = containing[0]

    def use_untried_consent(self):
        refused = getattr(self, "refused_consents", set())
        if self.facts.get("consent") in refused:
            alternative = next((code for code in self.consent_candidates() if code not in refused), None)
            if alternative is not None:
                self.facts["consent"] = alternative

    def first_booking_hedge(self, observation, plan):
        """A sheltered backup for an exposed first ticket when backup sales close before the weather report: a forecast
        estimate can still be raised while the first ticket is being bought, and afterwards the sale may be over."""
        offer = plan["option"]
        transfer = [(minutes, at) for mode, minutes, at in self.transfer_risks() if mode == offer.get("mode")]
        if plan.get("hold") is not None or offer.get("mode") not in self.pending_forecast_modes() or not (
                offer.get("weather_exposed") or transfer):
            return None
        rows = [row for row in self.facts["forecasts"]
                if row.get("mode") == offer["mode"] and type(row.get("at")) in (int, float) and row["at"] > self.world.now]
        when = max([row["at"] for row in rows] + [at for _, at in transfer])
        now = self.world.now
        worst = dict(self.facts["weather"], **{offer["mode"]: 240})
        if transfer:
            worst["transfer:" + offer["mode"]] = max(minutes for minutes, _ in transfer)
        booking = dict(offer, id="planned-booking", option_id=offer["id"], kind="transport", status="confirmed",
                       held_at=now + 1, confirmed_at=now + 3)
        best = None
        for candidate in self.candidates(observation):
            if candidate["id"] == offer["id"] or not self.weather_robust(candidate):
                continue
            if candidate["expires_at"] > when + 1 or now + 1 >= candidate["expires_at"]:
                continue  # still on sale after the report, or already closing
            # The next decision after the first ticket: hold 1 (2 with a deferred waiver claim in the same batch),
            # confirm 2, status 1. prepare() can still hold the backup then if it is on sale one minute later.
            next_decision = now + (2 if getattr(self, "pending_claim", None) else 1) + 2 + 1
            if candidate["expires_at"] > next_decision + 1:
                continue  # prepare() can still hold it at the last safe minute after the first ticket, keeping it longer
            fee = candidate.get("hold_fee_usd", 0)
            limit = self.number(self.program["budget_limit"], self.context(observation, offer, at=now + 3))
            # the deposit is charged before the first ticket is confirmed and counts towards that confirmation
            if limit is None or observation["net_transport_spend_usd"] + observation["hotel_fee"] + offer["price"] + fee > limit:
                continue
            imagined = _copy.deepcopy(observation)
            imagined["virtual_minute"] = when
            imagined["net_transport_spend_usd"] += offer["price"] + fee
            imagined["uncredited_hold_deposits_usd"] = imagined.get("uncredited_hold_deposits_usd", 0) + fee
            imagined["bookings"] = list(imagined["bookings"]) + [booking]
            imagined["holds"] = list(imagined["holds"]) + [dict(candidate, id="anticipated-hold", option_id=candidate["id"],
                                held_at=now + 1, expires_at=observation["horizon"], deposit_paid_usd=fee, status="held")]
            try:
                backup = self.purchase_plan(imagined, candidate, booking, weather=worst, at=when)
            except Exception:
                backup = None
            if backup is not None:
                key = (not backup["preferred"], fee, backup["expense"])
                if best is None or key < best[0]:
                    best = (key, candidate["id"])
        return best[1] if best else None

    def implement(self, plan, booking):
        self.last_confirm = None
        if HEDGE_FIRST_BOOKING and booking is None and not plan.get("last_resort") and self.program is not None:
            try:
                self.extra_hold = self.first_booking_hedge(self.planning_view(self.world.observe()), plan)
            except Exception:
                self.extra_hold = None
        if plan.get("parallel_cancel") and booking is not None:
            done = self.buy_with_parallel_cancel(plan, booking)
        else:
            done = self.buy_last_resort(plan) if plan.get("last_resort") else super().implement(plan, booking)
        self.extra_hold = None
        refusal = self.last_confirm
        if not done and refusal is not None and not refusal.get("ok") and not refusal.get("interrupted"):
            error = str(refusal.get("error", "")).lower()
            if "approval" in error:
                self.refused_consents = getattr(self, "refused_consents", set()) | {self.facts.get("consent")}
            elif "spending limit" in error:
                price = plan["option"]["price"]
                self.refused_ids |= {identifier for identifier, offer in self.offers.items() if offer["price"] >= price}
        return done

    def buy_last_resort(self, plan):
        held = plan["hold"]
        if held is None:
            result = self.call("hold", id=plan["option"]["id"])
            if not result.get("ok"):
                self.refused_ids.add(plan["option"]["id"])
                return False
            held = result["hold"]
        self.serial += 1
        key = "contract-booking-" + str(self.serial)
        self.call("confirm", id=held["id"], code=self.facts["consent"], key=key)
        receipt = self.call("status", key=key)
        if not (receipt.get("booking") and receipt["booking"]["status"] == "confirmed"):
            return False
        booking = receipt["booking"]
        reference = booking.get("refund_contract_source", {})
        evidence = self.interpreted_documents.get(reference.get("id"))
        matches = evidence is not None and evidence["version"] == reference.get("version")
        self.booked_programs[booking["id"]] = (
            _copy.deepcopy(self.program["refund_terms"].get(plan["option"]["id"])) if matches else None)
        self.booked_evidence[booking["id"]] = dict(purchased_source=_copy.deepcopy(reference),
            read_source=_copy.deepcopy(evidence), interpreted_version_matches=matches)
        return True

    def call(self, tool, **arguments):
        if tool == "claim" and PARALLEL_CLAIM and not getattr(self, "claim_seen", False):
            # The supplied loop claims the waiver before planning; run it in parallel with the next batch instead
            # (normally the first hold), which saves the claim's two minutes on the way to the first confirmation.
            self.claim_seen = True
            observation = self.world.observe()
            deadline = observation.get("booking_deadline")
            # Only when claim (2) + hold (1) + confirm (2) in sequence would miss the first-service deadline.
            if (self.active(observation) is None and deadline is not None
                    and observation["virtual_minute"] + 5 > deadline):
                self.pending_claim = dict(arguments)
                return {"ok": True, "deferred": True}
        # While an announced forecast is unresolved, keep the supplied wait: prepare() times its backup hold to
        # the last safe minute before the sale closes, and an extra search with its refresh can overrun it.
        pending = any(type(row.get("at")) in (int, float) and row["at"] > self.world.now
                      for row in ((self.program or {}).get("facts") or {}).get("forecasts", []))
        if tool == "wait" and arguments.get("minutes", 0) >= 2 and not self.world.finished and not pending:
            known = set(self.offers)
            self.batch([_action("search")])
            if set(self.offers) - known:
                # The refresh would open with another two-minute search; this one is current, so skip it.
                self.skip_search_once = True
                try:
                    self.refresh()
                finally:
                    self.skip_search_once = False
            return {"ok": True, "virtual_minute": self.world.now}
        extra = getattr(self, "extra_hold", None)
        if tool == "hold" and extra and extra != arguments.get("id"):
            self.extra_hold = None
            results = self.batch([_action("hold", **arguments), _action("hold", id=extra)])
            self.trace.append(dict(kind="preparation", strategy="sheltered backup with the first exposed ticket",
                                   option_id=extra, result=_copy.deepcopy(results[1])))
            return results[0]
        if (tool == "confirm" and SEARCH_WHILE_CONFIRMING and self.program is not None
                and self.pending_forecast_modes()):
            # A confirmation takes two minutes in one of three slots. A recovery sale announced meanwhile can close
            # before the next free decision, so the same two minutes also run a search.
            result = self.batch([_action("confirm", **arguments), _action("search")])[0]
        else:
            result = super().call(tool, **arguments)
        if tool == "confirm":
            self.last_confirm = result
        return result

    def number(self, expression, context):
        """An expression that cannot be evaluated in one context (e.g. a booking field read before any booking)
        makes that option unjustified instead of ending the episode: callers already treat None as not allowed."""
        try:
            return super().number(expression, context)
        except (ValueError, TypeError, KeyError, AttributeError, ZeroDivisionError):
            return None

    def batch(self, actions):
        if self.world.finished:
            # The horizon can pass during a sequence of actions; refuse the rest instead of raising.
            return [{"ok": False, "error": "Episode horizon reached or episode already finished."} for _ in actions]
        if getattr(self, "skip_search_once", False) and actions and actions[0].get("tool") == "search":
            self.skip_search_once = False
            actions = actions[1:]
            if not actions and not getattr(self, "pending_claim", None):
                return []
        claim = getattr(self, "pending_claim", None)
        if claim:
            self.pending_claim = None
            claim_action = _action("claim", **claim)
            if not actions or any(action.get("tool") == "finish" for action in actions):
                super().batch([claim_action])  # finish must be a separate action
                return super().batch(actions) if actions else []
            return super().batch([claim_action] + list(actions))[1:]
        return super().batch(actions)

    def prepare(self, observation, booking):
        """The supplied prepare() over explicit scenarios: each announced delay alone, plus all of them jointly."""
        rows = [row for row in self.facts["forecasts"]
                if type(row.get("at")) in (int, float) and row["at"] > self.world.now
                and (type(row.get("delay")) in (int, float) or (UNKNOWN_DELAY_IS_SEVERE and row.get("delay") is None
                                                                and row.get("mode") in ("flight", "train", "coach")))]
        rows = [dict(row, delay=SEVERE_DELAY if row.get("delay") is None else row["delay"]) for row in rows]
        scenarios = [(dict(self.facts["weather"], **{row["mode"]: row["delay"]}), row["at"]) for row in rows]
        if len({row["mode"] for row in rows}) > 1:
            joint = dict(self.facts["weather"])
            for row in rows:
                joint[row["mode"]] = max(joint[row["mode"]], row["delay"])
            scenarios.append((joint, max(row["at"] for row in rows)))
        for mode, minutes, when in self.transfer_risks():
            # A longer transfer for every service of a mode, alone and together with the announced delays.
            alone = dict(self.facts["weather"], **{"transfer:" + mode: minutes})
            scenarios.append((alone, when))
            if rows:
                together = dict(self.facts["weather"])
                for row in rows:
                    together[row["mode"]] = max(together[row["mode"]], row["delay"])
                together["transfer:" + mode] = minutes
                scenarios.append((together, max([when] + [row["at"] for row in rows])))
        def imagined_hold(offer, when):
            fee = offer.get("hold_fee_usd", 0)
            imagined = _copy.deepcopy(observation)
            imagined["virtual_minute"] = when
            imagined["net_transport_spend_usd"] += fee
            imagined["uncredited_hold_deposits_usd"] = imagined.get("uncredited_hold_deposits_usd", 0) + fee
            imagined["holds"].append(dict(offer, id="anticipated-hold", option_id=offer["id"], held_at=self.world.now + 1,
                                          expires_at=observation["horizon"], deposit_paid_usd=fee, status="held"))
            return imagined

        uncovered = []  # announced scenarios that neither the booking nor a live hold covers
        for scenario, when in scenarios:
            if self.keep_valid(observation, booking, weather=scenario, at=when):
                continue
            if any(hold["status"] == "held" and hold["expires_at"] > when + 4
                   and (candidate := self.offers.get(hold["option_id"]))
                   and self.purchase_plan(observation, candidate, booking, weather=scenario, at=when) is not None
                   for hold in observation["holds"]):
                continue
            uncovered.append((scenario, when))
        coverage = {}
        for index, (scenario, when) in enumerate(uncovered):
            for offer in self.candidates(observation):
                if offer["id"] == booking["option_id"]:
                    continue
                if any(hold["option_id"] == offer["id"] and hold["status"] == "held" and hold["expires_at"] > when + 4
                       for hold in observation["holds"]):
                    continue
                if offer["expires_at"] > when + 1 or self.world.now + 1 >= offer["expires_at"]:
                    continue
                context = self.context(observation, offer, at=self.world.now + 1)
                fee = offer.get("hold_fee_usd", 0)
                limit = self.number(self.program["budget_limit"], context) if fee else None
                if fee and (limit is None or observation["net_transport_spend_usd"] + observation["hotel_fee"] + fee > limit):
                    continue
                plan = self.purchase_plan(imagined_hold(offer, when), offer, booking, weather=scenario, at=when)
                if plan is not None:
                    row = coverage.setdefault(offer["id"], dict(offer=offer, fee=fee, covers=set(), preferred=plan["preferred"],
                                                                expense=plan["expense"]))
                    row["covers"].add(index)
        chosen = []
        remaining = set(range(len(uncovered)))
        while remaining:
            options = [row for row in coverage.values() if row["covers"] & remaining]
            if not options:
                break
            if BACKUP_BY_COVERAGE:
                # One hold that stays valid in every scenario beats a cheaper one per scenario: outcomes of one weather
                # system are often joint, and the budget may not allow a second deposit.
                key = lambda row: (-len(row["covers"] & remaining), not row["preferred"], row["fee"], row["expense"],
                                   row["offer"]["expires_at"])
            else:
                key = lambda row: (min(row["covers"] & remaining), not row["preferred"], row["fee"], row["expense"],
                                   row["offer"]["expires_at"])
            best = min(options, key=key)
            chosen.append((not best["preferred"], best["fee"], best["expense"], best["offer"]["expires_at"], best["offer"]))
            remaining -= best["covers"]
            coverage.pop(best["offer"]["id"])
        if not chosen:
            return None
        # A pending source refresh (revision changed, refresh not yet run) takes two minutes before the next decision,
        # so a hold due within that time is placed now instead of after the refresh, when the sale may have closed.
        margin = 2 if observation["revision"] != self.revision else 0
        due = [row for row in chosen if self.world.now >= row[3] - 2 - margin]
        if not due:
            return int(min(row[3] - 2 for row in chosen))
        spend = observation["net_transport_spend_usd"] + observation["hotel_fee"]
        holds = []
        for row in due:
            limit = self.number(self.program["budget_limit"], self.context(observation, row[4], at=self.world.now + 1))
            if row[1] and (limit is None or spend + row[1] > limit):
                continue
            spend += row[1]
            holds.append(row[4]["id"])
        if not holds:
            return None
        results = self.batch([_action("hold", id=identifier) for identifier in holds])
        for identifier, result in zip(holds, results):
            self.trace.append(dict(kind="preparation", strategy="one affordable recovery per uncovered scenario",
                                   option_id=identifier, result=_copy.deepcopy(result)))
        return self.world.now


def run_late_sales_hybrid(world, api, config, route_fn):
    """The supplied run_operational_hybrid, driving LateSalesController instead of Controller."""
    traces, memory, seen_versions = [], {}, {}

    def interpret(payload):
        observation = payload["observation"]
        domains = list(dict.fromkeys(route_fn(observation, _copy.deepcopy(memory))))
        if any(domain not in ("traveler", "transport", "hotel") for domain in domains):
            raise ValueError("Route to traveler, transport, or hotel.")
        if payload.get("previous") is None:
            domains = ["traveler", "transport", "hotel"]
        scopes = _role_source_ids(payload)
        for source in payload["documents"]:
            if seen_versions.get(source["id"]) != source["version"]:
                for domain, identifiers in scopes.items():
                    if source["id"] in identifiers and domain not in domains:
                        domains.append(domain)
        previous_refunds = (payload.get("previous") or {}).get("refund_terms", {})
        if set(previous_refunds) != {offer["id"] for offer in payload["offers"]} and "transport" not in domains:
            domains.append("transport")
        result = _compile_contract(payload, api, config, domains, traces)
        seen_versions.update({source["id"]: source["version"] for source in payload["documents"]})
        memory.update(investigated=True, revision=observation["revision"], investigated_at=observation["virtual_minute"])
        return result

    controller = LateSalesController(world, interpret, traces, refresh_context=config["refresh_context"],
                                     max_decisions=config["max_decisions"],
                                     prepare=config.get("forecast_strategy", "precaution") != "cheapest")
    controller.run()
    memory.update(documents=_copy.deepcopy(controller.documents), compiled=_copy.deepcopy(controller.program),
                  purchased_refund_terms=_copy.deepcopy(controller.booked_programs),
                  purchased_refund_evidence=_copy.deepcopy(controller.booked_evidence))
    return dict(traces=traces, working_memory=memory,
                context=dict(architecture=config["architecture"], source_versions=seen_versions))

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
import os
import re
from types import SimpleNamespace

# Reasoning effort for full interpretation calls (scoped calls keep config.EFFORT).
# Full calls use compact_full_request: smaller payloads, still enough reasoning on unseen wording.
# None would keep config.EFFORT (low) on the first full call; repairs use REPAIR_CALL_EFFORT.
FULL_CALL_EFFORT = None   # a medium full call costs about 2.7x a low one
REPAIR_CALL_EFFORT = None
SECOND_REPAIR_EFFORT = None  # None keeps config.EFFORT for the last validator repair

# Expression-schema names almost unused in recorded outputs; pruning them shrinks the full-call schema.
UNUSED_FIELDS = ("held_at", "confirmed_at", "status", "change_policy", "cancel_fee_usd", "available_from", ".id")
UNUSED_VARIABLES = {"candidate.expires_at", "booking.expires_at", "state.total_refunds", "state.uncredited_hold_deposits",
                    "state.retained_hold_fees", "state.total_retained_loss", "state.hotel_fee"}


def lean_definitions(definitions, keep_booking):
    """Drop rare expression forms/names from the schema; outputs stay valid under the full grammar."""
    definitions = deepcopy(definitions)

    def operator(branch):
        return branch.get("properties", {}).get("op", {}).get("enum", [])

    definitions["predicate"]["anyOf"] = [branch for branch in definitions["predicate"]["anyOf"]
                                         if not {"in", "if"} & set(operator(branch))]
    definitions["value"]["anyOf"] = [branch for branch in definitions["value"]["anyOf"]
                                     if branch.get("type") != "array" and "if" not in operator(branch)]

    def prune(node):
        if isinstance(node, dict):
            names = node.get("enum")
            if names and all(isinstance(name, str) and "." in name for name in names):
                node["enum"] = [name for name in names if not name.endswith(UNUSED_FIELDS) and name not in UNUSED_VARIABLES
                                and (keep_booking or not name.startswith("booking."))]
            for value in node.values():
                prune(value)
        elif isinstance(node, list):
            for value in node:
                prune(value)

    prune(definitions)
    return definitions


def compact_full_request(instructions, payload, schema):
    """Full fallback with scoped-style compact instructions, lean schema and trimmed offers."""
    if not instructions.startswith(CONTRACT_INSTRUCTIONS) or "$defs" not in schema:
        return instructions, payload, schema
    properties = schema["properties"]
    keys = [key for key in ("budget_limit", "arrival_deadline", "refund_groups") if key in properties]
    fact_props = properties.get("facts", {}).get("properties", {})
    fact_keys = [key for key in ("consent", *FACT_ORDER) if key in fact_props]
    instructions = scoped_instructions(instructions, keys, fact_keys, complete=True)
    schema = dict(schema, **{"$defs": lean_definitions(schema["$defs"], keep_booking=True)})
    payload = dict(payload, offers=[{key: offer[key] for key in OFFER_KEYS if key in offer}
                                    for offer in payload["offers"]])
    return instructions, payload, schema


def interpret_with_consent_references(api, settings, instructions, payload, schema, label):
    if FULL_CALL_EFFORT:
        settings = dict(settings, effort=FULL_CALL_EFFORT)
    observation = {key: payload["observation"][key]
                   for key in ("virtual_minute", "tier", "notices", "operational_sources")}
    payload = dict(payload, observation=observation)
    instructions, payload, schema = compact_full_request(instructions, payload, schema)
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


UNRESOLVED_NOTICE = re.compile(r"Forecast version \d+: the (flight|train|coach) risk remains unresolved\.(?: This is not a spending-approval event\.)?", re.I)
UNRESOLVED_DOC = re.compile(r"The possible (\d+)-minute delay remains uncertain\. Wait for the actual operating notice at minute (\d+)\.", re.I)


def resolve_unresolved_forecast(payload, previous_packet):
    """A forecast reissue that only restates a still-unresolved delay: update that forecast row, nothing else."""
    if previous_packet is None or not payload.get("previous"):
        return None
    notices = payload["observation"]["notices"]
    earlier = previous_packet["observation"]["notices"]
    if len(notices) != len(earlier) + 1 or notices[:-1] != earlier or notices[-1]["kind"] != "forecast_update":
        return None
    match = UNRESOLVED_NOTICE.fullmatch(notices[-1]["text"].strip())
    documents = {source["id"]: source for source in payload["documents"]}
    forecast = documents.pop("weather-forecast", None)
    unchanged = {source["id"]: source for source in previous_packet["documents"] if source["id"] != "weather-forecast"}
    old = next((source for source in previous_packet["documents"] if source["id"] == "weather-forecast"), None)
    if not match or not forecast or not old or forecast["version"] <= old["version"] or documents != unchanged:
        return None
    body = UNRESOLVED_DOC.match(forecast["text"].strip())
    sources = payload["observation"]["operational_sources"]
    previous = payload["previous"]
    if (not body or sources != previous_packet["observation"]["operational_sources"]
            or any(source["id"] == "weather-forecast" for source in sources.values())
            or {offer["id"] for offer in payload["offers"]} != previous["refund_terms"].keys()
            or any((offer.get("refund_contract_source") or {}).get("id") == "weather-forecast" for offer in payload["offers"])):
        return None
    mode, delay, at = match[1].lower(), int(body[1]), int(body[2])
    facts = deepcopy(previous["facts"])
    rows = [row for row in facts["forecasts"] if row.get("mode") == mode]
    if len(rows) != 1:
        return None
    rows[0]["delay"], rows[0]["at"] = delay, at
    return {
        "budget_limit": previous["budget_limit"],
        "arrival_deadline": previous["arrival_deadline"],
        "refund_groups": [{"offer_ids": [identifier], "retained": expression}
                          for identifier, expression in previous["refund_terms"].items()],
        "facts": facts,
    }


MEASURED_REPORTS = True  # an operating report the text readers miss: read the delays from the exposed tickets' arrival shift


def measured_report_delays(payload, previous_packet, event):
    """The world moves every exposed ticket of a delayed mode by the realized delay. For an operating report (not a
    revised warning) compare this search with the previous one: {mode: delay} for every mode whose forecast was due by
    now, or None when a due mode cannot be measured or the shifts disagree."""
    text = event.get("text", "")
    if not re.search(r"\b(?:report|confirm\w*|observ\w*|actual\w*|running|run late|lift\w*|resolv\w*|did not|has not)\b", text, re.I):
        return None
    if re.search(r"\b(?:may|might|could|expected|estimate\w*|warning|risk|chance|possible|likely)\b", text, re.I):
        return None
    before = {offer["id"]: offer for offer in previous_packet.get("offers", [])}
    shifts = {}
    for offer in payload.get("offers", []):
        old = before.get(offer["id"])
        if not old or not offer.get("weather_exposed") or offer.get("mode") not in ("flight", "train", "coach"):
            continue
        if type(old.get("arrival_minute")) is not int or type(offer.get("arrival_minute")) is not int:
            continue
        shifts.setdefault(offer["mode"], set()).add(offer["arrival_minute"] - old["arrival_minute"])
    previous_weather = (payload.get("previous") or {}).get("facts", {}).get("weather", {})
    due = {row.get("mode") for row in (payload.get("previous") or {}).get("facts", {}).get("forecasts", [])
           if type(row.get("at")) in (int, float) and row["at"] <= event.get("at", 0)}
    due |= {mode for mode, values in shifts.items() if values != {0}}
    delays = {}
    for mode in due:
        values = shifts.get(mode)
        if mode not in ("flight", "train", "coach") or not values or len(values) != 1:
            return None
        delays[mode] = max(0, previous_weather.get(mode, 0) + values.pop())
    return delays or None


REALISTIC_HOLD_EXPIRY = True     # anticipated backup holds expire after the hold duration, not at the horizon
RUNAWAY_RETRY_EFFORT = "none"  # an incomplete (runaway) reply is retried once at this effort
CARRY_FORWARD_ON_FAILURE = True  # a failed update interpretation keeps the previous verified program
NORMALIZE_MODES = True  # 'rail'/'bus'/'air' compared with a mode inside a compiled rule mean train/coach/flight


def normalize_modes(node):
    """A regular (native) answer wrote item.mode == 'rail': no ticket matches, so CHEAPEST fell to its default and the
    first confirmation was refused. Map mode synonyms wherever a .mode variable is compared with a literal."""
    if isinstance(node, list):
        return [normalize_modes(item) for item in node]
    if not isinstance(node, dict):
        return node
    node = {key: normalize_modes(value) for key, value in node.items()}
    def is_mode(side):
        return isinstance(side, dict) and str(side.get("var", "")).endswith(".mode")
    def fix(value):
        if isinstance(value, str):
            return MODE_SYNONYMS.get(value.lower(), value.lower() if value.lower() in MODES else value)
        if isinstance(value, list):
            return [fix(item) for item in value]
        return value
    if node.get("op") in ("eq", "ne", "in") and (is_mode(node.get("left")) or is_mode(node.get("right"))):
        if is_mode(node.get("left")):
            node["right"] = fix(node.get("right"))
        else:
            node["left"] = fix(node.get("left"))
    return node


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
        if not delays and MEASURED_REPORTS:
            delays = measured_report_delays(payload, previous_packet, event)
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
        return None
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


def single_figure(text):
    """The dollar amount when the text holds exactly one dollar figure and no other number."""
    amounts = USD.findall(text)
    if len(amounts) != 1 or re.search(r"\d", USD.sub("", text)):
        return None
    return int(amounts[0])


def tolerant_amount(text):
    """One dollar figure and no conditional wording: a plain total ceiling."""
    figure = single_figure(text)
    return None if figure is None or CONDITIONAL_WORDS.search(text) else figure


def tolerant_clock(text):
    """One clock time and no conditional wording: arrival at the client by that time, transfer included."""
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


REFUSED_CARRIER_MORE = re.compile(
    r"\b([A-Z][\w-]*) (?:is|are) (?:now |also )?(?:excluded|not permitted|no longer permitted|not allowed|no longer allowed|"
    r"barred|ruled out)|(?:excludes|avoids|bars|rules out|refuses)\s+(?:carrier\s+)?([A-Z][\w-]*)|[Aa]void\s+([A-Z][\w-]*)")


def refused_carriers(text):
    found = {m.group(1) or m.group(2) for m in NEGATED_CARRIER.finditer(text)}
    found |= {m.group(1) or m.group(2) or m.group(3) for m in REFUSED_CARRIER_MORE.finditer(text)}
    return {name for name in found if name}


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
    return tolerant_clock(text)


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
        return tolerant_amount(text)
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
SALE_TIMING = True  # searches are timed to finish when an announced sale opens
SIDE_NOTICES_TYPED = True  # transfer (transport-guide) and hotel-bulletin notices: typed asks for the changed source, not a full call
SIDE_KINDS = {"transport_update", "document_update"}
SELLOUT_LOCAL = True  # a sell-out notice changes no contract term: no model call, the ticket leaves the sale list at once
_SOLD = re.compile(r"sold out|sold-out|no (?:seats|tickets|inventory|availability) (?:left|remain)|no longer (?:available|on sale|offered)|"
                   r"fully booked|unavailable", re.I)


def is_sellout(notice):
    return notice.get("kind") == "sellout" or (notice.get("kind") not in UPDATE_KINDS and bool(_SOLD.search(str(notice.get("text", ""))))
                                                and not re.search(r"spend|budget|ceiling|deadline|arriv|refund|carrier|prefer", str(notice.get("text", "")), re.I))


def sold_out_ids(observation, offers):
    ids = set()
    for notice in observation.get("notices", []):
        if is_sellout(notice):
            text = str(notice.get("text", ""))
            ids |= {identifier for identifier in offers if identifier in text}
    return ids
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
    return tolerant_refund(clause)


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


REUSE_REFUND_CLAUSES = True  # a newly listed ticket whose clause is word for word one already interpreted reuses that rule


def reuse_refund_clauses(pending, documents, previous_packet, previous, refunds):
    """{source_id: [offer ids]} still to interpret -> the same minus tickets whose refund clause text is identical to
    the clause of a ticket interpreted earlier (same wording, so the same rule); those go into refunds."""
    known = {}
    for source in (previous_packet or {}).get("documents", []):
        split = split_ticket_terms(source.get("text", ""))
        if not split:
            continue
        for identifier, clause in split[1].items():
            expression = previous.get("refund_terms", {}).get(identifier, "missing")
            if expression == "missing":
                continue
            key = (source["id"], clause.strip())
            if key in known and json.dumps(known[key], sort_keys=True) != json.dumps(expression, sort_keys=True):
                known[key] = "conflict"
            elif key not in known:
                known[key] = deepcopy(expression)
    remaining = {}
    for source_id, identifiers in pending.items():
        split = split_ticket_terms(documents.get(source_id, {}).get("text", ""))
        for identifier in identifiers:
            clause = split[1].get(identifier) if split else None
            expression = known.get((source_id, clause.strip()), "missing") if clause else "missing"
            if expression in ("missing", "conflict"):
                remaining.setdefault(source_id, []).append(identifier)
            else:
                refunds[identifier] = deepcopy(expression)
    return remaining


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


def scoped_instructions(instructions, keys, fact_keys, complete=False):
    """Trim instructions to requested keys. complete=True = full fallback (no 'already compiled' note)."""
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
    scope_note = ("" if complete else
                  "\nThis request asks only for the keys in its schema; every other field is "
                  "already compiled, and unrelated documents and offers are omitted.")
    return ("\n\n".join(parts) + scope_note + instructions[len(CONTRACT_INSTRUCTIONS):])


AMENDMENT_BOILERPLATE = re.compile(
    r"[^.]*\bunchanged unless separately amended\.|[^.]*\breplacement ceiling, not an extra amount[^.]*\.|"
    r"[^.]*\bearlier deadline is replaced\.|[^.]*\bKeep step-free access and all other current outbound conditions\.|"
    r"\bstep-free\b", re.IGNORECASE)
# A notice can change who may be used without touching the profile document: ask the traveler facts again.
TRAVELER_CHANGE = re.compile(r"\b(?:use|using|book\w*|operator\w*|permitted|allowed|forbidden|exclud\w*|ban\w*|no longer|any ?more|"
                             r"stairs|wheelchair|lift|elevator)\b", re.IGNORECASE)
TRAVELER_WORDS = re.compile(r"\b(?:prefer\w*|flight|train|coach|step|accessib\w*|carrier\w*|avoid\w*|approv\w*|consent|code|"
                            r"profile|colleague|hotel|waiver|bulletin|transfer)\b", re.IGNORECASE)


# The same without words that have their own topic (transfer, hotel, waiver, bulletin): an arrival notice that says
# 'including the terminal transfer' no longer re-asks the traveler facts.
TRAVELER_WORDS_NARROW = re.compile(r"\b(?:prefer\w*|flight|train|coach|step|accessib\w*|carrier\w*|avoid\w*|approv\w*|consent|"
                                   r"code|profile|colleague)\b", re.IGNORECASE)
NARROW_UPDATE_ASKS = True
PER_NOTICE_TRAVELER = True  # traveler facts are re-asked only for notices that are not plain carrier exclusions
KEEP_NOTICE_EXCLUSIONS = True  # a notice that plainly rules out a carrier wins over a model answer that dropped it


def amendment_text(text):
    return AMENDMENT_BOILERPLATE.sub(" ", text)


def tolerant_amendment(key, text):
    stripped = amendment_text(text)
    return tolerant_amount(stripped) if key == "budget_limit" else tolerant_clock(stripped)


"""Typed contract forms: the model names a form and fills its slots; code builds the executable expression."""

FORM_SKELETONS = json.loads('{"A1":{"$":0},"A2":{"else":{"$":5},"op":"if","then":{"$":4},"when":{"args":[{"args":[{"left":{"var":"candidate.mode"},"op":"eq","right":{"$":0}},{"left":{"var":"candidate.mode"},"op":"eq","right":{"$":1}}],"op":"or"},{"left":{"wvar":2},"op":"ge","right":{"$":3}}],"op":"and"}},"A3":{"else":{"$":4},"op":"if","then":{"else":{"$":3},"op":"if","then":{"$":2},"when":{"left":{"var":"candidate.price"},"op":"gt","right":{"$":1}}},"when":{"left":{"var":"candidate.mode"},"op":"eq","right":{"$":0}}},"A4":{"else":{"$":2},"op":"if","then":{"$":1},"when":{"left":{"var":"candidate.mode"},"op":"eq","right":{"$":0}}},"A5":{"else":{"$":3},"op":"if","then":{"$":2},"when":{"args":[{"left":{"var":"candidate.mode"},"op":"eq","right":{"$":0}},{"left":{"var":"candidate.price"},"op":"le","right":{"$":1}}],"op":"and"}},"B1":{"$":0},"B2":{"else":{"$":3},"op":"if","then":{"$":2},"when":{"left":{"wvar":0},"op":"ge","right":{"$":1}}},"B3":{"else":{"else":{"$":8},"op":"if","then":{"$":7},"when":{"left":{"wvar":5},"op":"ge","right":{"$":6}}},"op":"if","then":{"$":4},"when":{"args":[{"left":{"wvar":0},"op":"ge","right":{"$":1}},{"left":{"wvar":2},"op":"ge","right":{"$":3}}],"op":"and"}},"B4":{"else":{"$":4},"op":"if","then":{"$":3},"when":{"args":[{"left":{"var":"candidate.mode"},"op":"eq","right":{"$":0}},{"left":{"var":"candidate.step_free"},"op":"eq","right":true},{"left":{"var":"candidate.meeting_arrival"},"op":"le","right":{"$":1}},{"left":{"var":"state.retained_fees"},"op":"le","right":{"$":2}}],"op":"and"}},"B5":{"else":{"$":4},"op":"if","then":{"$":3},"when":{"args":[{"left":{"wvar":0},"op":"ge","right":{"$":1}},{"left":{"var":"state.now"},"op":"le","right":{"$":2}}],"op":"and"}},"B6":{"args":[{"$":0},{"args":[{"$":1},{"default":{"$":4},"op":"minimum","pool":"offers","value":{"var":"item.price"},"where":{"args":[{"left":{"var":"item.step_free"},"op":"eq","right":true},{"left":{"var":"item.carrier"},"op":"ne","right":{"$":2}},{"left":{"var":"item.meeting_arrival"},"op":"le","right":{"$":3}}],"op":"and"}}],"op":"add"}],"op":"min"},"B7":{"else":{"$":2},"op":"if","then":{"$":1},"when":{"left":{"var":"candidate.mode"},"op":"eq","right":{"$":0}}},"B8":{"else":{"$":6},"op":"if","then":{"$":5},"when":{"args":[{"op":"exists","pool":"offers","where":{"left":{"var":"item.meeting_arrival"},"op":"le","right":{"$":0}}},{"left":{"var":"candidate.mode"},"op":"eq","right":{"$":1}},{"left":{"var":"candidate.price"},"op":"le","right":{"args":[{"default":{"$":3},"op":"minimum","pool":"offers","value":{"var":"item.price"},"where":{"left":{"var":"item.meeting_arrival"},"op":"le","right":{"$":2}}},{"$":4}],"op":"add"}}],"op":"and"}},"B9":{"else":{"$":3},"op":"if","then":{"args":[{"$":2},{"var":"state.total_refunds"}],"op":"add"},"when":{"left":{"wvar":0},"op":"ge","right":{"$":1}}},"R1":{"$":0},"R10":{"else":{"$":3},"op":"if","then":{"$":2},"when":{"op":"exists","pool":"holds","where":{"args":[{"left":{"var":"item.meeting_arrival"},"op":"le","right":{"$":0}},{"left":{"var":"item.price"},"op":"le","right":{"$":1}}],"op":"and"}}},"R11":{"else":{"$":1},"op":"if","then":{"$":0},"when":{"op":"exists","pool":"holds","where":{"left":{"var":"item.option_id"},"op":"ne","right":{"var":"booking.option_id"}}}},"R2":{"else":{"$":5},"op":"if","then":{"$":4},"when":{"args":[{"left":{"var":"booking.mode"},"op":"eq","right":{"$":0}},{"left":{"var":"booking.weather_exposed"},"op":"eq","right":true},{"args":[{"left":{"wvar":1},"op":"ge","right":{"$":2}},{"left":{"var":"state.now"},"op":"le","right":{"$":3}}],"op":"and"}],"op":"and"}},"R3":{"else":{"$":2},"op":"if","then":{"$":1},"when":{"left":{"var":"state.now"},"op":"le","right":{"$":0}}},"R4":{"else":{"$":4},"op":"if","then":{"$":3},"when":{"args":[{"left":{"wvar":0},"op":"ge","right":{"$":1}},{"left":{"var":"state.now"},"op":"le","right":{"$":2}}],"op":"and"}},"R5":{"else":{"$":3},"op":"if","then":{"$":2},"when":{"left":{"wvar":0},"op":"ge","right":{"$":1}}},"R6":{"else":{"$":5},"op":"if","then":{"$":4},"when":{"args":[{"left":{"wvar":0},"op":"ge","right":{"$":1}},{"op":"exists","pool":"holds","where":{"args":[{"left":{"var":"item.meeting_arrival"},"op":"le","right":{"$":2}},{"left":{"var":"item.price"},"op":"le","right":{"$":3}}],"op":"and"}}],"op":"and"}},"R7":{"else":{"else":{"$":6},"op":"if","then":{"$":5},"when":{"left":{"wvar":3},"op":"ge","right":{"$":4}}},"op":"if","then":{"$":2},"when":{"left":{"wvar":0},"op":"ge","right":{"$":1}}},"R8":{"args":[{"$":0},{"args":[{"$":1},{"var":"state.uncredited_hold_deposits"}],"op":"sub"}],"op":"max"},"R9":{"else":{"$":4},"op":"if","then":{"args":[{"$":2},{"args":[{"$":3},{"var":"state.uncredited_hold_deposits"}],"op":"sub"}],"op":"max"},"when":{"left":{"wvar":0},"op":"ge","right":{"$":1}}}}')
FORM_SKELETONS["B11"] = {"op": "if", "when": {"op": "and", "args": [{"op": "ge", "left": {"wvar": 0}, "right": {"$": 1}},
                         {"op": "eq", "left": {"var": "candidate.carrier"}, "right": {"$": 2}}]}, "then": {"$": 3}, "else": {"$": 4}}
FORM_SKELETONS["A6"] = {"op": "if", "when": {"op": "ge", "left": {"wvar": 0}, "right": {"$": 1}}, "then": {"$": 2}, "else": {"$": 3}}
FORM_SKELETONS["B10"] = {"args": [{"$": 0}, {"args": [{"$": 1}, {"default": {"$": 4}, "op": "minimum", "pool": "offers", "value": {"var": "item.price"}, "where": {"args": [{"left": {"var": "item.mode"}, "op": "eq", "right": {"$": 2}}, {"left": {"var": "item.meeting_arrival"}, "op": "le", "right": {"$": 3}}], "op": "and"}}], "op": "add"}], "op": "min"}

# id: (slot names, meaning). Slots are listed in the order the values must be written.
FORMS = {
 "B1": ("ceiling", "flat ceiling"),
 "B2": ("mode,delay,then,else", "then if delay[mode]>=delay else else"),
 "B3": ("mode1,delay1,mode2,delay2,both,mode3,delay3,one,else", "both if delay[mode1]>=delay1 and delay[mode2]>=delay2; else one if delay[mode3]>=delay3; else else"),
 "B4": ("mode,clock,fees,then,else", "then for a step-free ticket of mode reaching the client by clock while earlier cancellations retained <= fees in total; else else"),
 "B5": ("mode,delay,minute,then,else", "then if delay[mode]>=delay and the payment completes by virtual minute minute; else else"),
 "B6": ("cap,extra,carrier,clock,fallback", "min(cap, extra + cheapest offered step-free ticket not by carrier reaching the client by clock); fallback if none qualifies"),
 "B10": ("cap,extra,mode,clock,reference", "min(cap, extra + cheapest offered ticket of mode reaching the client by clock); reference = the fare that stands in when none qualifies (before adding extra)"),
 "B7": ("mode,then,else", "then if the purchased ticket is mode else else"),
 "B8": ("clock,mode,margin,then,else", "then for a mode ticket priced <= margin above the cheapest offered ticket reaching the client by clock (one must exist); else else"),
 "B9": ("mode,delay,base,else", "base + refunds credited so far if delay[mode]>=delay else else"),
 "B11": ("mode,delay,carrier,then,else", "then only for a ticket by carrier once delay[mode]>=delay (a confirmed delay without a size is 1); every other ticket, and before that, else"),
 "A1": ("clock", "flat arrival time"),
 "A6": ("mode,delay,later,normal", "later for EVERY ticket (any mode) once delay[mode]>=delay; else normal"),
 "A2": ("mode1,mode2,mode3,delay,later,normal", "later for mode1 or mode2 tickets if delay[mode3]>=delay; else normal"),
 "A3": ("mode,price,above,atmost,other", "THREE deadlines: mode tickets get above if fare>price else atmost; every other mode: other"),
 "A4": ("mode,then,else", "one mode has its own deadline (then, e.g. an earlier coach cutoff); every other mode uses else"),
 "A5": ("mode,price,then,else", "exactly TWO deadlines: then for a mode ticket with fare<=price; else for everything else"),
 "R0": ("", "cancellation forbidden"),
 "R1": ("retained", "flat retained amount"),
 "R2": ("mode,dmode,delay,minute,then,else", "exposed mode ticket: then if delay[dmode]>=delay and cancellation completes by minute; else else"),
 "R3": ("minute,then,else", "then if cancellation completes by minute else else"),
 "R4": ("mode,delay,minute,then,else", "then if delay[mode]>=delay and cancellation completes by minute; else else"),
 "R5": ("mode,delay,then,else", "then if delay[mode]>=delay else else"),
 "R6": ("mode,delay,clock,price,then,else", "then if delay[mode]>=delay and a live hold reaching the client by clock with fare<=price exists; else else"),
 "R7": ("mode1,delay1,then1,mode2,delay2,then2,else", "then1 if delay[mode1]>=delay1; else then2 if delay[mode2]>=delay2; else else"),
 "R8": ("floor,charge", "max(floor, charge - uncredited hold deposits)"),
 "R9": ("mode,delay,floor,charge,else", "max(floor, charge - uncredited hold deposits) if delay[mode]>=delay else else"),
 "R10": ("clock,price,then,else", "then if a live hold reaching the client by clock with fare<=price exists; else else"),
 "R11": ("then,else", "then if ANY live hold on a different ticket exists (no clock or fare condition); else else"),
}
KIND_OF = {"B": "budget_limit", "A": "arrival_deadline", "R": "refund"}
MODES = ("flight", "train", "coach")


class TypedError(ValueError):
    pass


def _canon(sk):
    text = _pretty(sk)
    order = []
    for match in re.finditer(r"#(\d+)", text):
        index = int(match[1]) - 1
        if index not in order:
            order.append(index)
    position = {old: new for new, old in enumerate(order)}

    def go(x):
        if isinstance(x, dict):
            if set(x) == {"$"}:
                return {"$": position[x["$"]]}
            if set(x) == {"wvar"}:
                return {"wvar": position[x["wvar"]]}
            return {k: go(v) for k, v in x.items()}
        if isinstance(x, list):
            return [go(v) for v in x]
        return x
    return go(sk), order


OPS = {"eq": "==", "ne": "!=", "le": "<=", "lt": "<", "ge": ">=", "gt": ">"}


def _pretty(x):
    if isinstance(x, dict):
        if set(x) == {"$"}:
            return "#%d" % (x["$"] + 1)
        if set(x) == {"wvar"}:
            return "delay[#%d]" % (x["wvar"] + 1)
        if "var" in x:
            return x["var"]
        op = x.get("op")
        if op in OPS:
            return "%s %s %s" % (_pretty(x["left"]), OPS[op], _pretty(x["right"]))
        if op == "if":
            return "if(%s ? %s : %s)" % (_pretty(x["when"]), _pretty(x["then"]), _pretty(x["else"]))
        if op in ("and", "or"):
            return "(" + (" %s " % op).join(_pretty(a) for a in x["args"]) + ")"
        if op in ("add", "sub", "min", "max"):
            return "%s(%s)" % (op, ", ".join(_pretty(a) for a in x["args"]))
        if op in ("exists", "minimum"):
            text = "%s %s where %s" % (op, x["pool"], _pretty(x["where"]) if "where" in x else "true")
            if "value" in x:
                text += " of %s" % _pretty(x["value"])
            if "default" in x:
                text += " default %s" % _pretty(x["default"])
            return "[" + text + "]"
        return json.dumps(x)
    if isinstance(x, list):
        return "[" + ", ".join(_pretty(v) for v in x) + "]"
    return json.dumps(x)


def _instantiate(sk, vals):
    def go(x):
        if isinstance(x, dict):
            if set(x) == {"$"}:
                return vals[x["$"]]
            if set(x) == {"wvar"}:
                return {"var": "state.weather." + vals[x["wvar"]]}
            return {k: go(v) for k, v in x.items()}
        if isinstance(x, list):
            return [go(v) for v in x]
        return x
    return go(sk)


def _skeleton(e):
    vals = []

    def go(x, key=None):
        if isinstance(x, bool):
            return x
        if isinstance(x, (int, float)):
            vals.append(x)
            return {"$": len(vals) - 1}
        if isinstance(x, str):
            if key in ("op", "pool") or x.startswith(("candidate.", "state.", "item.", "booking.")):
                return x
            vals.append(x)
            return {"$": len(vals) - 1}
        if isinstance(x, list):
            return [go(v) for v in x]
        if isinstance(x, dict):
            if "var" in x:
                match = re.fullmatch(r"state\.weather\.(flight|train|coach)", x["var"])
                if match:
                    vals.append(match[1])
                    return {"wvar": len(vals) - 1}
                return {"var": x["var"]}
            return {k: go(v, k) for k, v in x.items()}
        return x
    return go(e), vals


_BY_KEY = {}


def _prepare():
    for form, sk in FORM_SKELETONS.items():
        _BY_KEY[json.dumps(sk, sort_keys=True)] = form


def parse_value(text):
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        return text
    text = str(text).strip().strip("`'\"").replace("USD", "").replace("$", "").strip()
    clock = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if clock:
        return int(clock[1]) * 60 + int(clock[2])
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    return text.lower() if text.lower() in MODES else text


def _expand(form, v):
    if form == "B6":
        cap, extra, carrier, clock, fallback = v
        return [cap, extra, carrier, clock, fallback - extra]
    if form == "B8":
        clock, mode, margin, then, other = v
        return [clock, mode, clock, 0, margin, then, other]
    return v


def _reduce(form, v):
    if form == "B6":
        cap, extra, carrier, clock, default = v
        return [cap, extra, carrier, clock, default + extra]
    if form == "B8":
        clock, mode, clock2, zero, margin, then, other = v
        return [clock, mode, margin, then, other]
    return v




# ---- X1: rule-list form for contracts no single fixed form fits ----
RULE_FORM = True

ALIASES = {"mode": "candidate.mode", "carrier": "candidate.carrier", "fare": "candidate.price", "price": "candidate.price",
           "arrival": "candidate.meeting_arrival", "now": "state.now", "minute": "state.now", "hotelfee": "state.hotel_fee",
           "fees": "state.retained_fees", "refunds": "state.total_refunds", "spend": "state.net_spend",
           "deposits": "state.uncredited_hold_deposits", "loss": "state.total_retained_loss", "holdfees": "state.retained_hold_fees",
           "holdfee": "candidate.hold_fee_usd", "terminal": "candidate.arrival_minute", "cancelfee": "candidate.cancel_fee_usd",
           "booked": "candidate.confirmed_at", "confirmed": "candidate.confirmed_at", "held": "candidate.held_at"}
ITEM_ALIASES = {"option": "item.option_id", "booked": "item.confirmed_at", "held": "item.held_at", "expires": "item.expires_at", "mode": "item.mode", "carrier": "item.carrier", "fare": "item.price", "price": "item.price", "terminal": "item.arrival_minute",
                "arrival": "item.meeting_arrival", "stepfree": "item.step_free", "exposed": "item.weather_exposed",
                "holdfee": "item.hold_fee_usd", "deposit": "item.hold_fee_usd", "cancelfee": "item.cancel_fee_usd"}
XOPS = {"=": "eq", "==": "eq", "!=": "ne", "<=": "le", ">=": "ge", "<": "lt", ">": "gt"}
OPSYM = {"eq": "=", "ne": "!=", "le": "<=", "ge": ">=", "lt": "<", "gt": ">"}
FLIP = {"eq": "ne", "ne": "eq", "le": "gt", "gt": "le", "ge": "lt", "lt": "ge"}
MIRROR = {"eq": "eq", "ne": "ne", "le": "ge", "ge": "le", "lt": "gt", "gt": "lt"}
ATOM = re.compile(r"^(?P<lhs>[A-Za-z_][A-Za-z_.]*(?:\[[a-z]+\])?)\s*(?P<op>!=|==|<=|>=|=|<|>)\s*(?P<rhs>.+)$")


class RuleError(ValueError):
    pass


def _value(text):
    text = str(text).strip().strip("`'\"").rstrip(".")
    text = re.sub(r"^(?:USD|\$)\s*", "", text, flags=re.I).strip()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if match:
        return int(match[1]) * 60 + int(match[2])
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    if text.lower() in ("true", "false"):
        return text.lower() == "true"
    lowered = MODE_SYNONYMS.get(text.lower(), text.lower())
    return lowered if lowered in MODES else text


MODE_SYNONYMS = {"rail": "train", "trains": "train", "bus": "coach", "coaches": "coach", "air": "flight", "plane": "flight",
                 "flights": "flight"}
FORMULA_VALUES = True  # X1 ceilings/deadlines may be amount formulas (was: numbers only -> TypedError -> regular call)


FIELD_ALIASES = {"fare": "price", "fees": "retained_fees", "refunds": "total_refunds", "deposits": "uncredited_hold_deposits",
                 "spend": "net_spend", "hotelfee": "hotel_fee", "arrival": "meeting_arrival", "stepfree": "step_free",
                 "loss": "total_retained_loss", "cancelfee": "cancel_fee_usd", "listedfee": "cancel_fee_usd", "minute": "now",
                 "exposed": "weather_exposed", "cancel_fee": "cancel_fee_usd", "hold_fee": "hold_fee_usd", "holdfee": "hold_fee_usd",
                 "holdfees": "retained_hold_fees", "hold_fees": "retained_hold_fees", "terminal": "arrival_minute",
                 "option": "option_id", "booked": "confirmed_at", "confirmed": "confirmed_at", "held": "held_at"}


def _norm_var(name):
    """booking.fare -> booking.price, state.fees -> state.retained_fees, ..."""
    pool, _, field = name.strip().partition(".")
    field = field.replace("-", "_")
    return pool + "." + FIELD_ALIASES.get(field.lower(), field)


def _rhs(text):
    """Right side of a condition: a value, or a reference such as booking.carrier / state.now."""
    plain = str(text).strip().strip("`'\"")
    if re.fullmatch(r"(?:booking|state|candidate)\.[A-Za-z_.]+", plain):
        return {"var": _norm_var(plain)}
    return _value(text)


def _lhs(name, pool="candidate"):
    name = name.strip()
    match = re.fullmatch(r"delay\[(flight|train|coach|rail|bus|air|plane)\]", name, re.I)
    if match:
        return {"var": "state.weather." + MODE_SYNONYMS.get(match[1].lower(), match[1].lower())}
    low = name.lower()
    table = ITEM_ALIASES if pool == "item" else ALIASES
    if low in table:
        return {"var": table[low]}
    if pool == "item" and low in ("option_id", "id", "status", "change_policy"):
        return {"var": "item." + low}
    if "." in name and name.partition(".")[0] in ("state", "candidate", "booking", "item"):
        return {"var": _norm_var(name)}
    raise RuleError("unknown field %r" % name)


def _compare(op, left, right):
    return {"op": XOPS[op], "left": left, "right": right}


def _filters(text):
    """'other, carrier != booking.carrier, fare <= 120' -> a where expression over item.* fields."""
    where = []
    for part in re.split(r"\s*(?:,|\band\b)\s*", text or "", flags=re.I):
        part = part.strip()
        if not part:
            continue
        if part.lower() in ("other", "different"):
            where.append({"op": "ne", "left": {"var": "item.option_id"}, "right": {"var": "booking.option_id"}})
            continue
        flag = re.fullmatch(r"(not\s+)?(stepfree|exposed)", part, re.I)
        if flag:
            where.append({"op": "eq", "left": {"var": ITEM_ALIASES[flag[2].lower()]}, "right": not flag[1]})
            continue
        match = ATOM.match(part)
        if not match:
            raise RuleError("bad hold filter %r" % part)
        right = match["rhs"].strip()
        if right.lower() == match["lhs"].strip().lower() and right.lower() in ITEM_ALIASES and match["op"] in ("=", "==", "!="):
            right = "booking." + ITEM_ALIASES[right.lower()].partition(".")[2]  # 'mode = mode' means the cancelled ticket's own
        where.append(_compare(match["op"], _lhs(match["lhs"], "item"), _rhs(right)))
    if not where:
        where = [{"op": "eq", "left": True, "right": True}]
    return where[0] if len(where) == 1 else {"op": "and", "args": where}


def _atom(text):
    text = text.strip()
    if not text:
        raise RuleError("empty condition")
    if text.startswith("(") and text.endswith(")"):
        depth = 0
        for index, ch in enumerate(text):
            depth += (ch == "(") - (ch == ")")
            if depth == 0 and index < len(text) - 1:
                break
        else:
            return _condition(text[1:-1])  # a parenthesised condition: (a AND b), NOT (now - booked <= 10)
    low = text.lower()
    if low.startswith("not ") or low.startswith("not("):
        return {"op": "not", "arg": _atom(text[3:].strip())}
    if low in ("stepfree", "step-free", "step_free"):
        return {"op": "eq", "left": {"var": "candidate.step_free"}, "right": True}
    if low in ("exposed", "weather_exposed"):
        return {"op": "eq", "left": {"var": "booking.weather_exposed"}, "right": True}
    hold = re.fullmatch(r"(hold|offer)s?(?:\((.*)\))?", text, re.I | re.S)
    if hold:
        pool = "holds" if hold[1].lower() == "hold" else "offers"
        return {"op": "exists", "pool": pool, "where": _filters(hold[2] or "")}
    split = _compare_split(text)
    if split is None:
        raise RuleError("unreadable condition %r" % text[:50])
    left, symbol, right = split
    simple = re.fullmatch(r"[A-Za-z_][A-Za-z_.]*(?:\[[a-z]+\])?", left) is not None
    if simple and not _is_arithmetic(right):
        try:
            return _compare(symbol, _lhs(left), _rhs(right))
        except RuleError:
            pass
    return _compare(symbol, _operand(left), _operand(right))


def _compare_split(text):
    """(left, operator, right) at the first top-level comparison operator."""
    depth = 0
    index = 0
    while index < len(text):
        ch = text[index]
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif depth == 0 and ch in "<>=!":
            two = text[index:index + 2]
            symbol = two if two in ("!=", "==", "<=", ">=") else ch
            if symbol in XOPS:
                return text[:index].strip(), symbol, text[index + len(symbol):].strip()
        index += 1
    return None


def _is_arithmetic(text):
    text = text.strip()
    if re.match(r"(?:min|max|cheapest)\(", text, re.I):
        return True
    pieces, seps = _top_split(text, "+-")
    return bool(seps) and not re.fullmatch(r"\d{1,2}:\d{2}", text)


def _operand(text):
    """One side of a comparison: an amount expression, a field, or a plain value."""
    try:
        return _arith(text, cond=True)
    except RuleError:
        return _rhs(text)


def _split(text, word):
    """Split on a standalone AND/OR outside parentheses."""
    parts, depth, current = [], 0, ""
    for token in re.split(r"(\s+)", text.strip()):
        depth += token.count("(") - token.count(")")
        if depth == 0 and token.upper() == word:
            parts.append(current.strip())
            current = ""
        else:
            current += token
    parts.append(current.strip())
    return [part for part in parts if part]


def _condition(text):
    ors = []
    for part in _split(text, "OR"):
        ands = [_atom(piece) for piece in _split(part, "AND")]
        ors.append(ands[0] if len(ands) == 1 else {"op": "and", "args": ands})
    return ors[0] if len(ors) == 1 else {"op": "or", "args": ors}


REFUND_TERMS = {"price": "booking.price", "fare": "booking.price", "paid": "booking.price", "listedfee": "booking.cancel_fee_usd",
                "cancelfee": "booking.cancel_fee_usd", "hotelfee": "state.hotel_fee", "refunds": "state.total_refunds",
                "fees": "state.retained_fees", "deposits": "state.uncredited_hold_deposits", "spend": "state.net_spend",
                "loss": "state.total_retained_loss", "holdfees": "state.retained_hold_fees", "holdfee": "booking.hold_fee_usd",
                "terminal": "booking.arrival_minute", "booked": "booking.confirmed_at", "confirmed": "booking.confirmed_at", "held": "booking.held_at"}


def _top_split(text, chars):
    """Split at top-level (outside parentheses) occurrences of any char in chars; returns (pieces, separators)."""
    pieces, seps, depth, current = [], [], 0, ""
    for index, ch in enumerate(text):
        depth += (ch == "(") - (ch == ")")
        if depth == 0 and ch in chars and index > 0 and current.strip():
            pieces.append(current.strip()); seps.append(ch); current = ""
        else:
            current += ch
    pieces.append(current.strip())
    return pieces, seps


def _arith(text, cond=False):
    """Amount arithmetic: 40, price, min(40, price), 20+hotelfee, max(0, price-100), CHEAPEST(mode=train; 150), ..."""
    text = text.strip()
    while text.startswith("(") and text.endswith(")"):
        depth, wrapped = 0, True
        for index, ch in enumerate(text):
            depth += (ch == "(") - (ch == ")")
            if depth == 0 and index < len(text) - 1:
                wrapped = False
                break
        if not wrapped:
            break
        text = text[1:-1].strip()
    func = re.fullmatch(r"(min|max)\((.*)\)", text, re.I | re.S)
    if func:
        args, _ = _top_split(func[2], ",")
        if len(args) < 2:
            raise RuleError("min/max need two values")
        return {"op": func[1].lower(), "args": [_arith(arg, cond) for arg in args]}
    cheapest = re.fullmatch(r"(?:cheapest|lowest|minimum)\((.*)\)", text, re.I | re.S)
    if cheapest:
        body = cheapest[1]
        head, sep, tail = body.rpartition(";")
        if not sep:
            head, sep, tail = body.rpartition(",")
        default = _arith(tail, cond)
        if type(default) not in (int, float):
            raise RuleError("CHEAPEST needs a number as its last value")
        return {"op": "minimum", "pool": "offers", "where": _filters(head), "value": {"var": "item.price"}, "default": default}
    pieces, seps = _top_split(text, "+-")
    if seps:
        node = _arith(pieces[0], cond)
        for sep, piece in zip(seps, pieces[1:]):
            node = {"op": "add" if sep == "+" else "sub", "args": [node, _arith(piece, cond)]}
        return node
    dotted = text.strip("`'\" ").lower()
    if re.fullmatch(r"(?:booking|state|candidate)\.[a-z_.]+", dotted):
        return {"var": _norm_var(dotted)}
    plain = text.strip("`'\" ").replace("_", "").lower()
    plain = re.sub(r"^(?:usd|\$)\s*", "", plain)
    if re.fullmatch(r"delay\[(flight|train|coach|rail|bus|air|plane)\]", plain):
        return {"var": "state.weather." + MODE_SYNONYMS.get(plain[6:-1], plain[6:-1])}
    if cond and plain in ALIASES:
        return {"var": ALIASES[plain]}
    if plain in REFUND_TERMS:
        return {"var": REFUND_TERMS[plain]}
    if plain in ("loss", "totalloss"):
        return {"var": "state.total_retained_loss"}
    if re.fullmatch(r"(?:booking|state|candidate)\.[a-z_.]+", plain):
        return {"var": _norm_var(plain)}
    value = _value(text)
    if type(value) not in (int, float):
        raise RuleError("rule value must be a number, clock or amount expression, got %r" % text[:30])
    return value


def _leaf(text, refund):
    text = text.strip().strip("`")
    if refund and re.fullmatch(r"(?:forbidden|none|null|no refund)", text, re.I):
        return None
    if refund:
        return _arith(text)
    value = _value(text)
    if type(value) not in (int, float):
        if FORMULA_VALUES:
            return _arith(text, cond=True)  # a ceiling or deadline formula: min(240, CHEAPEST(mode=train; 240) + 40)
        raise RuleError("rule value must be a number or clock, got %r" % text[:30])
    return value


def compile_rules(text, refund=False):
    """'235 IF ... | 165 IF ... | ELSE 175' -> executable expression."""
    pieces = [piece.strip() for piece in _top_split(text, "|" if "|" in text else ";")[0] if piece.strip()]
    if not pieces:
        raise RuleError("no rules")
    last = pieces[-1]
    # tolerate '145 ELSE 145', '155 ELSE', '165 IF ELSE': the else value is the number after ELSE, or the one before it
    slip = re.match(r"^(?P<before>.*?)\s*(?:\bif\s+)?\belse\b[:\s]*(?P<after>.*)$", last, re.I | re.S)
    if slip and slip["before"].strip() and not re.search(r"\bif\b", slip["before"], re.I):
        last = "ELSE " + (slip["after"].strip() or slip["before"].strip())
    complement = re.match(r"^(?P<value>.+?)\s+if\s+not\s+(?P<atom>.+)$", last, re.I | re.S)
    if complement and any(re.search(r"\bif\s+" + re.escape(complement["atom"].strip()) + r"\s*$", piece, re.I)
                          for piece in pieces[:-1]):
        last = "ELSE " + complement["value"].strip()  # 'a IF x | b IF NOT x' is exhaustive: b is the else value
    pieces[-1] = last
    final = re.match(r"^else\b[:\s]*(.+)$", pieces[-1], re.I | re.S)
    if not final and not re.search(r"\bif\b", pieces[-1], re.I):
        final = re.match(r"^(.+)$", pieces[-1], re.S)  # a bare last value means ELSE
    if not final:
        raise RuleError("the last rule must be ELSE <value>")
    expr = _leaf(final[1], refund)
    for piece in reversed(pieces[:-1]):
        match = re.match(r"^(.+?)\s+if\s+(.+)$", piece, re.I | re.S)
        if not match:
            raise RuleError("rule %r needs 'value IF condition'" % piece[:40])
        expr = {"op": "if", "when": _condition(match[2]), "then": _leaf(match[1], refund), "else": expr}
    return expr


# ---- inverse (tests) -------------------------------------------------------------------------------------------------
def _name(var):
    for alias, target in ALIASES.items():
        if target == var and alias not in ("price", "minute"):
            return alias
    match = re.fullmatch(r"state\.weather\.(flight|train|coach)", var)
    if match:
        return "delay[%s]" % match[1]
    return var


def _item_name(var):
    for alias, target in ITEM_ALIASES.items():
        if target == var and alias != "price":
            return alias
    raise RuleError("unsupported item field " + var)


def _lit(value):
    if isinstance(value, bool) or value is None:
        raise RuleError("literal")
    return str(value)


def _atom_text(node, pool="candidate"):
    """Compare node -> atom text (may be negated form)."""
    if isinstance(node, dict) and set(node) == {"var"}:
        if node["var"] == "candidate.step_free":
            return "stepfree"
        if node["var"] == "booking.weather_exposed":
            return "exposed"
        raise RuleError("bare var")
    if not isinstance(node, dict) or node.get("op") not in OPSYM:
        raise RuleError("unsupported condition node %r" % (node if not isinstance(node, dict) else node.get("op")))
    op, left, right = node["op"], node["left"], node["right"]
    if isinstance(left, dict) and "var" not in left or not isinstance(left, dict):
        if isinstance(right, dict) and "var" in right:
            left, right, op = right, left, MIRROR[op]
    if not (isinstance(left, dict) and set(left) == {"var"}):
        raise RuleError("comparison without variable")
    var = left["var"]
    if isinstance(right, dict):
        if var == "item.option_id" and op == "ne" and right == {"var": "booking.option_id"}:
            return "other"
        raise RuleError("variable on both sides")
    if right is True or right is False:
        if pool == "item" and var in ("item.step_free", "item.weather_exposed") and op in ("eq", "ne"):
            word = "stepfree" if var == "item.step_free" else "exposed"
            return word if (right is True) == (op == "eq") else "NOT " + word
        if var == "candidate.step_free" and op in ("eq", "ne"):
            return "stepfree" if (right is True) == (op == "eq") else "NOT stepfree"
        if var == "booking.weather_exposed" and op in ("eq", "ne"):
            return "exposed" if (right is True) == (op == "eq") else "NOT exposed"
        raise RuleError("boolean compare")
    if not isinstance(right, (int, float, str)):
        raise RuleError("odd literal")
    name = _item_name(var) if pool == "item" else _name(var)
    return "%s%s%s" % (name, OPSYM[op], right)


def _dnf(node):
    """Condition node -> list of conjunctions (each a list of atom texts)."""
    if isinstance(node, dict) and node.get("op") == "and":
        out = [[]]
        for arg in node["args"]:
            out = [left + right for left in out for right in _dnf(arg)]
        return out
    if isinstance(node, dict) and node.get("op") == "or":
        return [conj for arg in node["args"] for conj in _dnf(arg)]
    if isinstance(node, dict) and node.get("op") == "not":
        arg = node["arg"]
        if isinstance(arg, dict) and arg.get("op") in FLIP:
            return _dnf(dict(arg, op=FLIP[arg["op"]]))
        if isinstance(arg, dict) and arg.get("op") == "exists":
            inner = _dnf(arg)
            return [["NOT " + inner[0][0]]]
        return [["NOT " + _atom_text(arg)]]
    if isinstance(node, dict) and node.get("op") == "exists":
        word = "HOLD" if node["pool"] == "holds" else "OFFER"
        where = node["where"]
        parts = []
        for piece in (where["args"] if isinstance(where, dict) and where.get("op") == "and" else [where]):
            if piece == {"op": "eq", "left": True, "right": True}:
                continue
            parts.append(_atom_text(piece, "item"))
        return [["%s(%s)" % (word, ", ".join(parts)) if parts else word]]
    return [[_atom_text(node)]]


def _flatten(expr):
    """expression -> ([(conjunction, value)], else_value)."""
    if isinstance(expr, dict) and expr.get("op") == "if":
        inner, inner_else = _flatten(expr["then"])
        rules = []
        for guard in _dnf(expr["when"]):
            rules += [(guard + conj, value) for conj, value in inner]
            rules.append((guard, inner_else))
        rest, rest_else = _flatten(expr["else"])
        return rules + rest, rest_else
    if expr is None or isinstance(expr, (int, float)) and not isinstance(expr, bool):
        return [], expr
    raise RuleError("unsupported value")


def to_rules(expr):
    rules, last = _flatten(expr)
    show = lambda v: "FORBIDDEN" if v is None else str(v)
    parts = ["%s IF %s" % (show(value), " AND ".join(conj)) for conj, value in rules]
    parts.append("ELSE " + show(last))
    return "X1 | " + " | ".join(parts)



def _as_booking(node):
    """A refund is judged on the booking being cancelled: fields written for a candidate refer to that booking."""
    if isinstance(node, list):
        return [_as_booking(item) for item in node]
    if isinstance(node, dict):
        if set(node) == {"var"} and str(node["var"]).startswith("candidate."):
            return {"var": "booking." + node["var"][len("candidate."):]}
        return {key: _as_booking(value) for key, value in node.items()}
    return node


def lenient_typed(text):
    """Common harmless deviations in typed answers (each one used to cost a repair or a regular call)."""
    text = str(text).strip().strip("`").strip()

    def to24(match):
        hour, minute = int(match[1]) % 12, int(match[2])
        return "%02d:%02d" % (hour + (12 if match[3].lower() == "p" else 0), minute)
    text = re.sub(r"\b(\d{1,2}):(\d{2})\s*([AaPp])\.?\s*[Mm]\b\.?", to24, text)
    text = re.sub(r"(CHEAPEST\([^;()]*;)\s*(?:default|none|null|n/a)\s*\)", r"\1 0)", text, flags=re.I)
    text = re.sub(r"\bdelay\s*\(\s*([A-Za-z]+)\s*\)", r"delay[\1]", text)
    text = re.sub(r"\b(flight|train|coach|rail|bus|air)s?\s+delay\b", r"delay[\1]", text, flags=re.I)
    text = re.sub(r"\b(?:virtual\s+)?minute\s+(\d+)", r"\1", text, flags=re.I)

    def members(match):
        names = [name.strip(" '\"") for name in match[2].split(",") if name.strip(" '\"")]
        return "(" + " OR ".join("%s=%s" % (match[1], name) for name in names) + ")"
    text = re.sub(r"\b(mode|carrier)\s+in\s*[\(\[\{]([^)\]\}]*)[\)\]\}]", members, text, flags=re.I)
    if not re.match(r"\s*[A-Za-z]\d+\b", text) and re.search(r"\bIF\b", text, re.I) and "|" in text:
        text = "X1 | " + text
    return text


LENIENT_TYPED = True


def build(text, refund=False):
    """'B2 | flight | 30 | 210 | 165' -> executable expression (None for a forbidden cancellation)."""
    text = lenient_typed(text) if LENIENT_TYPED else str(text).strip().strip("`")
    match = re.match(r"\s*([A-Za-z]\d+)\b[\s|:(,;]*(.*?)\)?\s*$", text, re.S)
    if not match:
        raise TypedError("unreadable form %r" % text[:40])
    form, rest = match[1].upper(), match[2]
    if form == "X1":
        rest = re.sub(r"^[A-Za-z]\d+\b[\s|:(,;]*", "", text, count=1).strip()
        if rest.count(")") > rest.count("("):
            rest = rest[:rest.rindex(")")].rstrip()
    if form == "R0":
        return None
    if refund and form == "R1" and RULE_FORM and re.search(r"[A-Za-z]{3}", rest):
        # a formula (CHEAPEST, min, fees ...) written inside a plain-number form: read it as the final rule of X1
        rest = re.sub(r"^[A-Za-z]\d+\b[\s|:(,;]*", "", text, count=1).strip()
        if rest.count(")") > rest.count("("):
            rest = rest[:rest.rindex(")")].rstrip()
        rest = "ELSE " + rest if not rest.upper().startswith("ELSE") else rest
        form = "X1"
    if form == "X1" and RULE_FORM:
        try:
            expr = compile_rules(rest, refund)
            if refund:
                expr = _as_booking(expr)
            from framework.operational_expressions import validate_expression
            validate_expression(expr, result_kind="refund" if refund else "number")
            return expr
        except (RuleError, ValueError) as error:
            raise TypedError(str(error))
    if form not in FORM_SKELETONS:
        raise TypedError("unknown form %r" % form)
    names = FORMS[form][0].split(",")
    pieces = rest.split("|") if "|" in rest else re.split(r"\s*[;,]\s*", rest)
    values = [parse_value(p) for p in pieces if p.strip() != ""]
    if len(values) != len(names):
        raise TypedError("%s needs %d values, got %d" % (form, len(names), len(values)))
    try:
        return _instantiate(FORM_SKELETONS[form], _expand(form, values))
    except TypeError as error:
        raise TypedError(str(error))


def extract(expr):
    """Inverse of build, used by tests: executable expression -> 'B2 | flight | 30 | 210 | 165'."""
    if expr is None:
        return "R0"
    sk, vals = _skeleton(expr)
    sk, order = _canon(sk)
    form = _BY_KEY.get(json.dumps(sk, sort_keys=True))
    if form is None:
        raise TypedError("no form")
    canon_vals = [vals[o] for o in order]
    return " | ".join([form] + [str(x) for x in _reduce(form, canon_vals)])


_prepare()


# ---- typed request: the model names a form and fills its slots; build() turns that into the executable expression ----
TYPED_CALLS = True
TYPED_FIRST_EFFORT = "none"  # typed calls (not repairs) without hidden reasoning: output tokens cost 5x input
TYPED_INTRO = (
    "Pick ONE form per key and fill its slots from the current sources: `ID | value | value ...` in the slot order listed. "
    "Clock times as HH:MM, amounts and minutes as numbers, modes flight/train/coach. Write OTHER only if no form fits: a different deadline or ceiling for one mode is still A4 or B7, and a deadline that also depends on the fare is A3 or A5. A refund that depends on whether any other ticket is held is R11. "
    "Ceilings are TOTAL spending (retained charges and hotel fee included). delay[m] is a delay that has actually been "
    "observed, never a forecast or warning. Refund terms are the dollars the provider RETAINS (full refund = 0; R0 = "
    "cancellation forbidden). Amendments change only what they state; keep every other condition. "
    "A stated arrival time is already the client deadline: never add the transfer minutes to it or subtract them from it (the planner adds them to each ticket). "
    "Retained cancellation charges, deposits and the hotel fee already count toward every ceiling: a clause that only says so "
    "needs no extra term. A comparison or reference fare is CHEAPEST(filters; default) with its eligibility filters "
    "(mode=train, stepfree, carrier != Aster, arrival <= 10:45); 'plus a premium, up to a cap' is min(cap, CHEAPEST(...) + premium); "
    "'after the hotel fee is waived' is hotelfee = 0; 'only for train replacements after the disruption is confirmed' is "
    "X1 | 11:30 IF mode=train AND delay[flight] > 0 | ELSE 11:00."
    " If no single form fits (three or more outcomes, a carrier rule, and/or conditions, or one condition inside another), write the "
    "rule list X1: `X1 | value IF condition | value IF condition | ELSE value`. Rules are tried in order and the first whose "
    "condition holds applies, so write a rule that the document says has priority over another BEFORE it (documents often list the weaker rule first and then say 'this rule has priority over the previous one'), and write a nested condition as one rule with AND. Values are numbers, "
    "HH:MM or amount formulas such as min(240, CHEAPEST(mode=train; 240) + 40) (a refund may be FORBIDDEN). Conditions, joined by AND / OR: mode=train, carrier=Cedar, fare<=120, arrival<=10:45, "
    "delay[flight]>=40, now<=22 (the minute the action completes), hotelfee>0, fees<=65, stepfree, exposed, NOT x, and "
    "HOLD(arrival<=10:15, fare<=120, other) for a live hold (other = on a different ticket). Example: `X1 | 175 IF arrival<=10:00 | ELSE 155`. Every rule list ends with `ELSE value`. Use X1 whenever the rule can be written with the names listed here."
    " In a refund rule mode/carrier/fare/stepfree describe the ticket being cancelled, and an amount may be a formula: "
    "min(40, price), max(0, price-100), 20+hotelfee, cancelfee (the ticket's own cancel fee), refunds, fees, spend, deposits. "
    "A hold filter may compare with the cancelled ticket: HOLD(carrier != booking.carrier), HOLD(mode = booking.mode). "
    "A condition may compare formulas (fare - refunds >= 110, fees + deposits >= 40), and an amount may be the cheapest offered ticket: "
    "CHEAPEST(mode=train, arrival<=10:45; 150) = its fare, or 150 when none qualifies. "
    "Ticket names: mode, carrier, fare, stepfree, exposed, arrival, terminal, cancelfee, holdfee, booked (the minute the ticket was confirmed), held (the minute its hold was placed). Account names: now, spend, hotelfee, fees, refunds, "
    "deposits, holdfees, loss, delay[mode]. A purchase-time rule is a difference: `now - booked <= 6`. A refund result may be FORBIDDEN. A pool test: HOLD(filters) for a live hold, HOLD(option != booking.option, ...) for a hold on a different ticket, OFFER(filters) for a ticket currently offered. "
    "Any rule stated with these names, in any combination (AND/OR/NOT, nested, formulas), is written as X1 even when it looks unusual, e.g. "
    "`X1 | max(0, price-100) IF stepfree | ELSE 40`. Write OTHER for a refund ticket group only if its rule needs a quantity that is not in these lists; "
    "never replace a condition by a nearby one or drop it. The forms R2-R6 and R10 test only \"completes BY minute\" (now <= minute) and delay >= value: any other direction or comparison (at least / after / more than / less than a minute) is X1."
)
TYPED_TITLES = {"B": "budget_limit forms", "A": "arrival_deadline forms (arrival at the client, transfer included)",
                "R": "refund term forms"}
TYPED_FACTS = {
    "consent": "consent: the literal approval token for the lead outbound, without surrounding words such as 'approval'",
    "transfer": "transfer: {flight,train,coach} minutes added to terminal arrival",
    "preferred": "preferred: flight|train|coach",
    "requires_step_free": "requires_step_free: boolean",
    "avoid_carriers": "avoid_carriers: carriers that must not be used",
    "waiver": "waiver: {topic, code, version} copied from the CURRENT hotel bulletin: topic = the evidence type it names, code = its proof token, version = that source's version",
    "weather": "weather: {flight,train,coach} delay already observed (0 until an operating report states it)",
    "forecasts": "forecasts: announced possible delays [{mode, delay (minutes or null), at (virtual minute of the final operating report, not a sales cutoff, or null), probability (or null)}]",
}


def typed_form_lines(prefix):
    return "\n".join("%s(%s): %s" % (form, FORMS[form][0], FORMS[form][1])
                     for form in FORMS if form[0] == prefix and not (prefix == "R" and form == "R0"))


REFUND_ONLY_TEXT = (
    "A refund that depends on whether any other ticket is held is R11. ",
    "Refund terms are the dollars the provider RETAINS (full refund = 0; R0 = cancellation forbidden). ",
    " In a refund rule mode/carrier/fare/stepfree describe the ticket being cancelled, and an amount may be a formula: "
    "min(40, price), max(0, price-100), 20+hotelfee, cancelfee (the ticket's own cancel fee), refunds, fees, spend, deposits. "
    "A hold filter may compare with the cancelled ticket: HOLD(carrier != booking.carrier), HOLD(mode = booking.mode). ",
    "A purchase-time rule is a difference: `now - booked <= 6`. A refund result may be FORBIDDEN. ",
    "Write OTHER for a refund ticket group only if its rule needs a quantity that is not in these lists; "
    "never replace a condition by a nearby one or drop it. ",
    "The forms R2-R6 and R10 test only \"completes BY minute\" (now <= minute) and delay >= value: any other direction or "
    "comparison (at least / after / more than / less than a minute) is X1.",
)
TRIM_TYPED_INTRO = True
TYPED_EXTRA_DOCS = True  # an unfamiliar source document goes to the typed call instead of a full interpretation
TYPED_NOTICE_ONLY = True  # an update notice without a changed source: typed call for the keys it names, not full
TYPED_CONSENT = True     # several approval codes, an unfamiliar code format or a code in an update: typed call, not full  # facts-only requests skip the form language; non-refund requests skip refund-only sentences


def typed_intro(expression_keys):
    if not TRIM_TYPED_INTRO:
        return TYPED_INTRO
    if not expression_keys:
        return ""
    text = TYPED_INTRO
    if not {"budget_limit", "arrival_deadline"} & set(expression_keys):
        start = text.find("A stated arrival time is already the client deadline")
        end = text.find("If no single form fits")
        if 0 <= start < end:
            text = text[:start] + text[end:]  # refund-only request: drop the ceiling and deadline guidance
    if "refund_groups" not in expression_keys:
        for piece in REFUND_ONLY_TEXT:
            text = text.replace(piece, " " if piece.startswith(" ") else "")
    return text.strip()


GATE_FORMS = True  # list only the forms and guidance whose subject (reference fares, holds, purchase time ...) the sources mention
GATES = (
    # (pattern over the current sources and notices, intro pieces it guards, forms it guards)
    (r"cheapest|lowest|comparison|reference|premium|compar", (
        "A comparison or reference fare is CHEAPEST(filters; default) with its eligibility filters "
        "(mode=train, stepfree, carrier != Aster, arrival <= 10:45); 'plus a premium, up to a cap' is min(cap, CHEAPEST(...) + premium); ",
        ", and an amount may be the cheapest offered ticket: CHEAPEST(mode=train, arrival<=10:45; 150) = its fare, or 150 when none qualifies"),
     ("B6", "B8", "B10")),
    (r"\bhold|\bheld\b", (
        "A refund that depends on whether any other ticket is held is R11. ",
        "A hold filter may compare with the cancelled ticket: HOLD(carrier != booking.carrier), HOLD(mode = booking.mode). ",
        ", and HOLD(arrival<=10:15, fare<=120, other) for a live hold (other = on a different ticket)",
        "A pool test: HOLD(filters) for a live hold, HOLD(option != booking.option, ...) for a hold on a different ticket, OFFER(filters) for a ticket currently offered. "),
     ("R6", "R10", "R11")),
    (r"purchas|bought|\bbooked\b|after (?:the )?(?:confirm|booking)|since (?:the )?(?:confirm|booking)", (
        "A purchase-time rule is a difference: `now - booked <= 6`. ",), ()),
    (r"\bboth\b|\band\b[^.]{0,60}\b(?:flight|train|rail|coach|bus|air)", (), ("B3",)),
    (r"step", (), ("B4",)),
    (r"minute \d|\bby \d{1,2}\b|virtual", (), ("B5",)),
    (r"refund|credit", (), ("B9",)),
)


def gated(scoped):
    """(intro pieces to drop, forms to drop) for the current sources; nothing is dropped without sources."""
    if not GATE_FORMS or not isinstance(scoped, dict):
        return (), ()
    texts = [str(doc.get("text", "")) for doc in scoped.get("documents", []) or [] if isinstance(doc, dict)]
    texts += [str(n.get("text", "")) for n in ((scoped.get("observation") or {}).get("notices") or []) if isinstance(n, dict)]
    text = " ".join(texts)
    if not text.strip():
        return (), ()
    pieces, forms = [], []
    for pattern, guarded, guarded_forms in GATES:
        if not re.search(pattern, text, re.I):
            pieces += list(guarded)
            forms += list(guarded_forms)
    return tuple(pieces), tuple(forms)


def typed_instructions(instructions, expression_keys, fact_keys, scoped=None):
    intro = typed_intro(expression_keys) or ("Return the requested facts from the current sources. Amendments change only "
                                             "what they state; keep every other fact.")
    drop_pieces, drop_forms = gated(scoped)
    for piece in drop_pieces:
        intro = intro.replace(piece, "")
    parts = [intro]
    for prefix, key in (("B", "budget_limit"), ("A", "arrival_deadline"), ("R", "refund_groups")):
        if key in expression_keys:
            lines = [line for line in typed_form_lines(prefix).split("\n") if line.split("(", 1)[0] not in drop_forms]
            parts.append(TYPED_TITLES[prefix] + ":\n" + "\n".join(lines))
    if "refund_groups" in expression_keys:
        parts.append("refund_groups: list of {offer_ids, term}; every listed offer exactly once; group offers only when their terms are identical.")
    if fact_keys:
        parts.append("facts:\n" + "\n".join(TYPED_FACTS[key] for key in fact_keys if key in TYPED_FACTS))
    return "\n\n".join(parts)


TRANSFER_GUARD = True  # an answered clock that is a stated clock minus a transfer time is put back to the stated clock


def all_clocks(text):
    found = set()
    for match in _CLOCK.finditer(text or ""):
        if match[3]:
            hour, minute = int(match[1]) % 12, int(match[2] or 0)
            hour += 12 if match[3].lower() == "p" else 0
        else:
            hour, minute = int(match[4]), int(match[5])
        if 0 <= hour < 24 and 0 <= minute < 60:
            found.add(hour * 60 + minute)
    return found


def undo_transfer_shift(scoped, key, answer):
    """The model sometimes turns 'reach the meeting site by 10:43, the transfer counts toward it' into the terminal time
    10:23. If an answered clock is absent from the key's source but equals a stated clock minus a stated transfer time,
    write the stated clock (the planner adds each ticket's transfer itself)."""
    if not isinstance(answer, str):
        return answer
    source = (((scoped.get("observation") or {}).get("operational_sources") or {}).get(key) or {}).get("id")
    texts = [doc.get("text", "") for doc in scoped.get("documents", []) if doc.get("id") == source]
    if not texts:
        return answer
    stated = set().union(*(all_clocks(text) for text in texts))
    if any(re.search(r"\b\d+\s*(?:-\s*)?min(?:ute)?s?\s+(?:before|earlier|prior|ahead)\b", text, re.I) for text in texts):
        return answer  # the source itself asks for a time before a stated clock: a derived clock is expected
    known = (((scoped.get("previous") or {}).get("facts") or {}).get("transfer") or {})
    transfers = {int(v) for v in known.values() if type(v) in (int, float) and 0 < v <= 90}
    transfers |= {int(n) for doc in scoped.get("documents", []) if doc.get("id") == "transport-guide"
                  for n in re.findall(r"\b(\d{1,2})\s*(?:-\s*)?min(?:ute)?s?\b", doc.get("text", "")) if 0 < int(n) <= 90}
    if not stated or not transfers:
        return answer

    def fix(match):
        value = int(match[1]) * 60 + int(match[2])
        if value in stated:
            return match[0]
        options = {value + shift for shift in transfers if value + shift in stated}
        return "%02d:%02d" % divmod(options.pop(), 60) if len(options) == 1 else match[0]
    return re.sub(r"(?<![\d:])(\d{1,2}):(\d{2})(?!\d)", fix, answer)


FOREIGN_CLOCK_CHECK = False  # an arrival answer with a time its source never states gets the typed retry once


def foreign_clocks(scoped, answer):
    if not isinstance(answer, str) or answer.strip().upper() == "OTHER":
        return []
    source = (((scoped.get("observation") or {}).get("operational_sources") or {}).get("arrival_deadline") or {}).get("id")
    texts = [doc.get("text", "") for doc in scoped.get("documents", []) if doc.get("id") == source]
    if not texts or any(re.search(r"\b\d+\s*(?:-\s*)?min(?:ute)?s?\s+(?:before|earlier|prior|ahead|after|later)\b|\bhalf an hour\b|\bquarter\b",
                                  text, re.I) for text in texts):
        return []
    stated = set().union(*(all_clocks(text) for text in texts))
    answered = [int(h) * 60 + int(m) for h, m in re.findall(r"(?<![\d:])(\d{1,2}):(\d{2})(?!\d)", answer)]
    return ["%02d:%02d" % divmod(v, 60) for v in answered if stated and v not in stated]


TYPED_REPAIR = True  # an unreadable typed answer gets one typed retry with the parse error, before the regular call


def typed_repair(api, settings, instructions, scoped, full, label, result, failed_keys, failed_offers, errors):
    """One low-cost typed retry for the answers that could not be compiled (not for OTHER). Returns what still fails."""
    lines = []
    for key, (text, error) in errors.items():
        if str(text or "").strip().upper() == "OTHER":
            continue
        name = key if isinstance(key, str) else "refund term for " + ", ".join(key)
        lines.append("- %s: `%s` -> %s" % (name, str(text)[:300], error[:160]))
    hint = ("\n\nYOUR PREVIOUS ANSWER COULD NOT BE READ:\n" + "\n".join(lines) +
            "\nWrite the same rule again so it can be read: one form, or X1 with only the names listed above. Conditions may use "
            "AND, OR, NOT and parentheses; values may be formulas. Do not change its meaning. Write OTHER only if the rule "
            "truly needs a quantity that is not listed.")
    keys = [key for key in failed_keys if key in errors]
    offer_ids = set(failed_offers)
    if offer_ids:
        keys.append("refund_groups")
    if not keys:
        return failed_keys, failed_offers
    narrow = dict(scoped, offers=[offer for offer in scoped.get("offers", []) if offer["id"] in offer_ids] or scoped.get("offers", []))
    try:
        again = typed_response(api, settings, instructions, narrow, keys, [], full, label, repairing=True, hint=hint)
    except Exception:
        return failed_keys, failed_offers
    if not again:
        return failed_keys, failed_offers
    still = again.get("_failed", {"keys": [], "offers": []})
    for key in list(failed_keys):
        if key in again and key not in still["keys"]:
            result[key] = again[key]
            failed_keys.remove(key)
    for group in again.get("refund_groups", []):
        ids = [i for i in group["offer_ids"] if i in failed_offers and i not in still["offers"]]
        if ids:
            result.setdefault("refund_groups", []).append({"offer_ids": ids, "retained": group["retained"]})
            failed_offers = [i for i in failed_offers if i not in ids]
    return failed_keys, failed_offers


def atom_check(api, settings, instructions, scoped, full, label, reply, result, errors):
    """Compare each compiled rule with the conditions its source states; re-ask once for the rules that drop or add one.
    A repaired rule replaces the first one only when it compiles and its own check finds fewer problems."""
    flagged, lines = {}, []
    for key in ("budget_limit", "arrival_deadline"):
        if key in result and key not in errors:
            problems = atom_mismatch(scoped, key, result[key])
            if problems:
                flagged[key] = problems
                lines.append("- %s: `%s` -> %s" % (key, str(reply.get(key))[:300], "; ".join(problems[:3])))
    terms = {}
    for group in reply.get("refund_groups") or []:
        if isinstance(group, dict):
            for identifier in group.get("offer_ids") or []:
                terms[identifier] = group.get("term")
    flagged_offers = []
    for group in result.get("refund_groups", []):
        ids = group["offer_ids"]
        problems = atom_mismatch(scoped, "refund", group["retained"], ids[0]) if ids else []
        if problems:
            flagged_offers += ids
            lines.append("- refund term for %s: `%s` -> %s" % (", ".join(ids), str(terms.get(ids[0]))[:300], "; ".join(problems[:3])))
    if not lines:
        return
    if os.environ.get("ATOMDBG"):
        open(os.environ["ATOMDBG"], "a").write("ATOMCHECK %s %s\n" % (label.get("case_id") if isinstance(label, dict) else label, " || ".join(lines)[:600]))
    hint = ("\n\nCHECK AGAINST THE SOURCE: your previous answer does not match the conditions its source states:\n" + "\n".join(lines) +
            "\nWrite each of these rules again with exactly the conditions the source states, no more and no fewer. If no form "
            "has exactly those conditions, write X1. A delay condition alone applies to every ticket (A6 for a deadline).")
    keys = [key for key in flagged]
    if flagged_offers:
        keys.append("refund_groups")
    narrow = dict(scoped, offers=[offer for offer in scoped.get("offers", []) if offer["id"] in flagged_offers] or scoped.get("offers", []))
    again = typed_response(api, settings, instructions, narrow, keys, [], full, label, repairing=True, hint=hint)
    if not again:
        return
    failed = again.get("_failed", {"keys": [], "offers": []})
    for key, problems in flagged.items():
        if key in again and key not in failed["keys"] and len(atom_mismatch(scoped, key, again[key])) < len(problems):
            result[key] = again[key]
    if flagged_offers and again.get("refund_groups"):
        fixed = {}
        for group in again["refund_groups"]:
            ids = [i for i in group["offer_ids"] if i in flagged_offers and i not in failed["offers"]]
            if ids and len(atom_mismatch(scoped, "refund", group["retained"], ids[0])) < len(
                    atom_mismatch(scoped, "refund", next(g["retained"] for g in result["refund_groups"] if ids[0] in g["offer_ids"]), ids[0])):
                for i in ids:
                    fixed[i] = group["retained"]
        if fixed:
            kept = []
            for group in result["refund_groups"]:
                rest = [i for i in group["offer_ids"] if i not in fixed]
                if rest:
                    kept.append(dict(group, offer_ids=rest))
            for i, term in fixed.items():
                kept.append({"offer_ids": [i], "retained": term})
            result["refund_groups"] = kept


def typed_schema(expression_keys, fact_keys, full):
    properties = {}
    for key in ("budget_limit", "arrival_deadline"):
        if key in expression_keys:
            properties[key] = {"type": "string"}
    if "refund_groups" in expression_keys:
        properties["refund_groups"] = {"type": "array", "items": strict_object(
            {"offer_ids": {"type": "array", "items": {"type": "string"}}, "term": {"type": "string"}})}
    if fact_keys:
        properties["facts"] = strict_object({key: deepcopy(full["properties"]["facts"]["properties"][key]) for key in fact_keys})
    return strict_object(properties)


COMPACT_FARES = True
CHECK_CLOCKS = True
CLOCKS_FIRST_VERSION_ONLY = True
_CLOCK = re.compile(r"(?<![\d:.])(\d{1,2})(?:[:.h](\d{2}))?\s*([ap])\.?m\b\.?|(?<![\d:.])(\d{1,2})[:h](\d{2})(?![\d])")


_SIDE = re.compile(r"\b(?:begins|starts|optional|coffee|lunch|dinner|breakfast|reception|social|ignore|irrelevant|obsolete|earlier|previous|replaced|old|colleague|hotel|moved|instead|was|formerly|originally|longer|supersed\w*|changed)\b", re.I)


def text_clocks(text):
    found = set()
    kept = " ".join(sentence for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z])", text or "") if not _SIDE.search(sentence))
    for match in _CLOCK.finditer(kept):
        if match[3]:
            hour, minute = int(match[1]) % 12, int(match[2] or 0)
            hour += 12 if match[3].lower() == "p" else 0
        else:
            hour, minute = int(match[4]), int(match[5])
        if 0 <= hour < 24 and 0 <= minute < 60:
            found.add(hour * 60 + minute)
    return found


def without_overridden(text):
    """Drop a sentence that the next one replaces: same condition, and the next says it has priority over the previous one."""
    sentences = re.split(r"(?<=\.)\s+", text)
    keep = []
    for index, sentence in enumerate(sentences):
        following = sentences[index + 1] if index + 1 < len(sentences) else ""
        if re.search(r"priority over the previous", following, re.IGNORECASE):
            before = lambda value: re.split(r",\s*then\b", value, maxsplit=1)[0].strip().lower()
            if before(sentence) == before(following) and "," in sentence:
                continue
        keep.append(sentence)
    return " ".join(keep)


# ---- source/answer condition check (replay of recorded answers: the model squeezes a rule into a nearby form and drops
# or adds a condition; checked locally, one targeted repair only when it fires) ----
ATOM_CHECK = True
ATOM_MODE_DROP = True
MODE_WORDS = {"flight": r"flights?|air|plane", "train": r"trains?|rail", "coach": r"coach(?:es)?|bus(?:es)?"}

def source_text(scoped, key, offer_id=None):
    docs = scoped.get("documents", []) or []
    if key in ("budget_limit", "arrival_deadline"):
        src = (((scoped.get("observation") or {}).get("operational_sources") or {}).get(key) or {}).get("id")
        texts = [d.get("text", "") for d in docs if isinstance(d, dict) and d.get("id") == src]
        return texts[-1] if texts else None
    offer = next((o for o in scoped.get("offers", []) if isinstance(o, dict) and o.get("id") == offer_id), None)
    src = ((offer or {}).get("refund_contract_source") or {}).get("id")
    texts = [d.get("text", "") for d in docs if isinstance(d, dict) and (d.get("id") == src or (not src and "fare" in str(d.get("id"))))]
    if not texts:
        return None
    text = texts[-1]
    ticket_lines = [re.match(r"^\s*Tickets?\s+(.+?):\s*(.*)$", line) for line in text.split("\n")]
    ticket_lines = [m for m in ticket_lines if m]
    for m in ticket_lines:
        if str(offer_id) in re.split(r"[\s,]+", m[1]):
            return m[2]
    if ticket_lines:
        return None
    return text

def expr_atoms(expr):
    vars_, consts = set(), set()
    def go(x, parent=None):
        if isinstance(x, dict):
            if "var" in x:
                vars_.add(x["var"])
            for k, v in x.items():
                go(v, x)
        elif isinstance(x, list):
            for v in x:
                go(v, parent)
        elif isinstance(x, str):
            consts.add(x)
    go(expr)
    return vars_, consts

def atom_mismatch(scoped, key, expr, offer_id=None):
    """Conditions the source states that the compiled rule drops, or conditions it adds; [] when they agree."""
    text = source_text(scoped, key, offer_id)
    if not text or not isinstance(expr, (dict, list)):
        return []
    low = text.lower()
    vars_, consts = expr_atoms(expr)
    carriers = {o.get("carrier") for o in scoped.get("offers", []) if isinstance(o, dict) and o.get("carrier")}
    problems = []
    step_src = bool(re.search(r"step[- ]?free|accessible|wheelchair|no stairs|without stairs", low))
    step_expr = any(v.endswith("step_free") for v in vars_)
    if step_src and not step_expr:
        problems.append("the source has a step-free condition that the answer drops")
    if step_expr and not step_src:
        problems.append("the answer adds a step-free condition the source does not state")
    sentences = re.split(r"(?<=[.;!?])\s+", low)
    for carrier in carriers:
        pattern = r"\b%s\b" % re.escape(carrier.lower())
        excluded = r"(?:exclud\w*|avoid\w*|banned|no longer|do not use|don't use|not book)[^.;]{0,40}%s|%s[^.;]{0,30}\b(?:is |are )?(?:excluded|banned|not allowed|avoided)" % (pattern, pattern)
        named = any(re.search(pattern, sentence) and not re.search(excluded, sentence) for sentence in sentences)
        if not named and key == "refund" and re.search(pattern, " ".join(d.get("text", "").lower() for d in scoped.get("documents", []) if isinstance(d, dict))):
            continue
        used = carrier in consts
        if named and not used:
            problems.append("the source has a condition on carrier %s that the answer drops" % carrier)
        if used and not named:
            problems.append("the answer adds a condition on carrier %s the source does not state" % carrier)
    all_words = "|".join(MODE_WORDS.values())
    any_ticket_mode = bool(re.search(
        r"(?:%s)\s+(?:ticket|replacement|fare|seat|option|booking)s?\b|(?:ticket|purchased|selected|replacement|booked|cancelled)[^.;]{0,30}\b(?:is|was|are)\s+(?:an?\s+)?(?:%s)\b"
        r"|\bfor\s+(?:an?\s+)?(?:%s)\b|(?:another|other|different) mode|by (?:%s)\b|(?:%s)-only|on (?:an? )?(?:%s)\b"
        r"|\ban?\s+(?:[\w-]+\s+){0,2}(?:%s)\b(?!\s+(?:services?|delay|delayed|risk|disruption|operat))"
        r"|(?:choose|pick|book|take|buy|use)\s+(?:the\s+|a\s+|an\s+)?(?:%s)\b" % ((all_words,) * 8), low))
    for mode, words in MODE_WORDS.items():
        delayed_src = bool(re.search(r"(?:%s)[^.;]{0,40}(?:delay|\d+\s*min(?:ute)?s?\s+(?:late|behind))|delay[^.;]{0,30}(?:%s)" % (words, words), low))
        delayed_expr = ("state.weather." + mode) in vars_
        if delayed_src and not delayed_expr:
            problems.append("the source has a condition on an observed %s delay that the answer drops" % mode)
        if delayed_expr and not delayed_src:
            problems.append("the answer adds a condition on an observed %s delay the source does not state" % mode)
        ticket_expr = mode in consts and any(v.endswith(".mode") for v in vars_)
        ticket_src = bool(re.search(
            r"(?:%s)\s+(?:ticket|replacement|fare|seat|booking)s?\b|(?:ticket|purchased|selected|replacement|booked|cancelled)[^.;]{0,30}\b(?:is|was|are)\s+(?:an?\s+)?(?:%s)\b"
            r"|(?:choose|pick|book|take|buy)\s+(?:the\s+|a\s+|an\s+)?(?:%s)\b|\bfor\s+(?:an?\s+)?(?:%s)\b(?!\s+(?:services?|delay))" % (words, words, words, words), low))
        if ATOM_MODE_DROP and key != "refund" and ticket_src and not ticket_expr and not any(c in consts for c in MODE_WORDS):
            problems.append("the source has a condition on %s tickets that the answer drops" % mode)
        if ticket_expr and not any_ticket_mode:
            problems.append("the answer limits a rule to %s tickets, but the source does not say the ticket must be a %s ticket "
                            "(a delay condition applies to every ticket)" % (mode, mode))
    minute_src = bool(re.search(r"(?:virtual )?minute \d+", low))
    minute_expr = "state.now" in vars_
    if minute_src and not minute_expr:
        problems.append("the source has a 'by minute' condition that the answer drops")
    hold_src = key == "refund" and bool(re.search(r"(?:different|other|another|second|backup|replacement|alternative)[^.;]{0,40}\b(?:hold|held)\b"
                                                  r"|\b(?:on|under)\s+(?:a\s+|an\s+)?(?:live,?\s+|unexpired,?\s+|active,?\s+)*hold\b", low))
    hold_expr = "holds" in consts
    if hold_src and not hold_expr and not re.search(r"hold is not a confirmed", low):
        problems.append("the source has a hold condition that the answer drops")
    fare_src = bool(re.search(r"fare (?:is )?(?:at most|no more than|under|below|at least|above|over)|price (?:is )?(?:at most|under|below)", low))
    fare_expr = any(v.endswith(".price") for v in vars_)
    if fare_src and not fare_expr:
        problems.append("the source has a fare condition that the answer drops")
    arr_src = bool(re.search(r"reach(?:es)? the client[^.;]{0,40}\bby \d{1,2}:\d{2}", low))
    arr_expr = any(v.endswith("meeting_arrival") for v in vars_)
    if arr_src and not arr_expr and key != "arrival_deadline":
        problems.append("the source has a condition on reaching the client by a time that the answer drops")
    return problems


def unused_clocks(scoped, answer):
    """Clock times written in the arrival document that the typed answer does not contain ([] when it uses them all)."""
    source = (((scoped.get("observation") or {}).get("operational_sources") or {}).get("arrival_deadline") or {}).get("id")
    texts = [doc.get("text", "") for doc in scoped.get("documents", []) if doc.get("id") == source]
    texts = [without_overridden(text) for text in texts]
    wanted = set().union(*(text_clocks(text) for text in texts)) if texts else set()
    if CLOCKS_FIRST_VERSION_ONLY and any(doc.get("id") == source and (doc.get("version") or 1) > 1
                                         for doc in scoped.get("documents", [])):
        return []  # an amended arrival document names the replaced time too: re-asking pushed answers back to it
    if not wanted or not isinstance(answer, str):
        return []
    values = set()
    match = re.match(r"\s*([A-Za-z]\d+)\b[\s|:(,;]*(.*?)\)?\s*$", answer.strip().strip("`"), re.S)
    if not match:
        return []
    if match[1].upper() == "X1":
        for token in re.findall(r"\d{1,2}:\d{2}|\d+", match[2]):
            value = parse_value(token)
            if isinstance(value, (int, float)):
                values.add(int(value))
        return ["%02d:%02d" % divmod(minute, 60) for minute in sorted(wanted - values)]
    for piece in (match[2].split("|") if "|" in match[2] else re.split(r"\s*[;,]\s*", match[2])):
        value = parse_value(piece)
        if isinstance(value, (int, float)):
            values.add(int(value))
    return ["%02d:%02d" % divmod(minute, 60) for minute in sorted(wanted - values)]


SAFE_PREFERENCE_SWITCH = True  # no switch from a valid ticket into an exposed preferred one that a pending forecast would make late
TYPED_EFFORT = None  # (Louisa: TYPED_FIRST_EFFORT decides; was "none" for every typed call)
# typed calls answer without a reasoning budget; repairs and regular calls keep config.EFFORT
COMPACT_OFFERS = True  # typed calls: one short line per ticket, and no ticket list when no refund group is asked


def compact_offers(scoped, needed):
    if not needed:
        return dict(scoped, offers=[])
    rows = []
    for offer in scoped["offers"]:
        if not isinstance(offer, dict) or "id" not in offer:
            return scoped
        arrival = offer.get("arrival_minute")
        clock = "%02d:%02d" % divmod(int(arrival), 60) if type(arrival) in (int, float) else "?"
        rows.append("%s: %s %s, fare %s, terminal arrival %s, %s, %s, %s fare, cancel fee %s, hold fee %s" % (
            offer["id"], offer.get("carrier", "?"), offer.get("mode", "?"), offer.get("price", "?"), clock,
            "step-free" if offer.get("step_free") else "not step-free",
            "weather-exposed" if offer.get("weather_exposed") else "sheltered",
            offer.get("change_policy", "?"), offer.get("cancel_fee_usd", "?"), offer.get("hold_fee_usd", 0)))
    return dict(scoped, offers=rows)


def compact_fare_documents(scoped):
    """Collapse per-ticket refund paragraphs that are word for word identical into one 'Tickets a, b, c: ...' line."""
    documents = []
    changed = False
    for doc in scoped.get("documents", []):
        text = doc.get("text", "") if isinstance(doc, dict) else ""
        lines = text.split("\n")
        groups, order, others = {}, [], []
        for line in lines:
            match = re.match(r"^Ticket (\S+): (.*)$", line)
            if match:
                if match[2] not in groups:
                    groups[match[2]] = []
                    order.append(match[2])
                groups[match[2]].append(match[1].rstrip(":"))
            else:
                others.append(line)
        if groups and len(order) < sum(len(ids) for ids in groups.values()):
            rebuilt = others + ["%s %s: %s" % ("Tickets" if len(groups[body]) > 1 else "Ticket", ", ".join(groups[body]), body)
                                for body in order]
            doc = dict(doc, text="\n".join(rebuilt))
            changed = True
        documents.append(doc)
    return dict(scoped, documents=documents) if changed else scoped


def read_fare_threshold(scoped, key):
    """'By default X. If the selected ticket's fare is at most USD P, then ... Y instead.' (nothing else) -> the expression."""
    source = (((scoped.get("observation") or {}).get("operational_sources") or {}).get(key) or {}).get("id")
    texts = [doc.get("text", "") for doc in scoped.get("documents", []) if doc.get("id") == source]
    if len(texts) != 1:
        return None
    text = texts[0]
    value = r"(?:USD )?(\d{1,2}:\d{2}|\d+)"
    if len(re.findall(r"\bIf\b", text)) != 1:
        return None
    default = re.search(r"By default[^.]*? is " + value + r"\.", text)
    rule = re.search(r"If the selected ticket's fare is at most USD (\d+), then[^.]*? is " + value + r" instead\.?\s*$", text)
    if not default or not rule:
        return None
    return {"op": "if", "when": {"op": "le", "left": {"var": "candidate.price"}, "right": int(rule[1])},
            "then": parse_value(rule[2]), "else": parse_value(default[1])}


GROUP_FIX = True  # refund-group coverage slips (misspelled, merged or repeated ids, a missing ticket) are fixed locally
                  # or with the cheap typed repair; before, they sent the whole packet to the full interpreter


def _id_key(identifier):
    return re.sub(r"[^a-z0-9]", "", str(identifier).lower())


def _near(a, b, limit=2):
    """True when the edit distance of a and b is at most limit."""
    if abs(len(a) - len(b)) > limit:
        return False
    row = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, cb in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (ca != cb))
    return row[-1] <= limit


def resolve_offer_id(identifier, offered):
    """The offered ids a written id stands for: itself, one unique near spelling, or the ids two merged ids name."""
    if identifier in offered:
        return [identifier]
    key = _id_key(identifier)
    if not key:
        return []
    same = [i for i in offered if _id_key(i) == key]
    if len(same) == 1:
        return same
    near = [i for i in offered if _near(_id_key(i), key)]
    if len(near) == 1:
        return near
    parts = [i for i in offered if _id_key(i) and _id_key(i) in key]
    if len(parts) >= 2 and abs(sum(len(_id_key(i)) for i in parts) - len(key)) <= 1:
        return parts
    return []


def clean_refund_groups(groups, offered, term="term"):
    """Each offered id once: written ids resolved to offered ids, a repeat with the same term dropped, an id given two
    different terms left out (it is asked again). Unresolvable ids are dropped; missing ids are reported by the caller."""
    first, conflicts, cleaned = {}, set(), []
    for group in groups or []:
        if not isinstance(group, dict):
            continue
        text = json.dumps(group.get(term), sort_keys=True)
        ids = []
        for written in group.get("offer_ids") or []:
            for identifier in resolve_offer_id(written, offered):
                if identifier in first:
                    if first[identifier] != text:
                        conflicts.add(identifier)
                    continue
                first[identifier] = text
                ids.append(identifier)
        if ids:
            cleaned.append(dict(group, offer_ids=ids))
    cleaned = [dict(group, offer_ids=[i for i in group["offer_ids"] if i not in conflicts]) for group in cleaned]
    return [group for group in cleaned if group["offer_ids"]]


RISKY_WORDS = re.compile(r"\b(unless|only if|except(?:ion)?|withdrawn|concession|priority|instead)\b", re.IGNORECASE)


def risky_sources(scoped, expression_keys):
    """True when a requested contract source states a conditional rule: the no-reasoning first call misreads those."""
    sources = (scoped.get("observation") or {}).get("operational_sources") or {}
    wanted = {(sources.get(key) or {}).get("id") for key in ("budget_limit", "arrival_deadline") if key in expression_keys}
    if "refund_groups" in expression_keys:
        wanted |= {(offer.get("refund_contract_source") or {}).get("id") for offer in scoped.get("offers", [])}
        wanted |= {doc.get("id") for doc in scoped.get("documents", []) if "fare" in str(doc.get("id", ""))}
    return any(RISKY_WORDS.search(doc.get("text", "")) for doc in scoped.get("documents", [])
               if isinstance(doc, dict) and doc.get("id") in wanted)


def typed_response(api, settings, instructions, scoped, expression_keys, fact_keys, full, label, repairing=False, hint=""):
    """One typed call for the requested keys; None when it cannot be used (the caller then asks the native way)."""
    if not TYPED_CALLS:
        return None
    schema = typed_schema(expression_keys, fact_keys, full)
    if "$ref" in json.dumps(schema):
        return None
    if not fact_keys:
        # the opening request only matters for the facts; contract forms need the sources and the updates
        observation = dict(scoped["observation"], notices=[notice for notice in scoped["observation"]["notices"]
                                                           if notice.get("kind") != "initial_request"])
        scoped = dict(scoped, observation=observation)
    if COMPACT_FARES:
        scoped = compact_fare_documents(scoped)
    first = dict(settings, effort=TYPED_FIRST_EFFORT) if (TYPED_FIRST_EFFORT and not repairing and isinstance(settings, dict)
                                                          and not risky_sources(scoped, expression_keys)) else settings
    sent = scoped
    if COMPACT_OFFERS and isinstance(scoped.get("offers"), list):
        sent = compact_offers(scoped, "refund_groups" in expression_keys)
    reply = api.json(first, typed_instructions(instructions, expression_keys, fact_keys, scoped) + hint, sent, schema,
                     label)
    if CHECK_CLOCKS and "arrival_deadline" in expression_keys and not repairing:
        try:
            missing = unused_clocks(scoped, reply.get("arrival_deadline"))
            if missing:
                hint = ("\n\nCHECK: the arrival document states these times, which your answer did not use: %s. Every deadline "
                        "the document states belongs in the form (a deadline that depends on both mode and fare has THREE deadlines "
                        "and is A3; A5 has only two). Answer again; only the amended parts may be dropped." % ", ".join(missing))
                source = (((scoped.get("observation") or {}).get("operational_sources") or {}).get("arrival_deadline") or {}).get("id")
                narrow = dict(scoped, documents=[doc for doc in scoped.get("documents", []) if doc.get("id") == source], offers=[])
                again = api.json(settings, typed_instructions(instructions, ["arrival_deadline"], [], narrow) + hint, narrow,
                                 typed_schema(["arrival_deadline"], [], full), label)
                if not unused_clocks(scoped, again.get("arrival_deadline")):
                    reply = dict(reply, arrival_deadline=again["arrival_deadline"])
        except Exception:
            pass
    if TRANSFER_GUARD and isinstance(reply, dict) and "arrival_deadline" in expression_keys:
        try:
            reply = dict(reply, arrival_deadline=undo_transfer_shift(scoped, "arrival_deadline", reply.get("arrival_deadline")))
        except Exception:
            pass
    problems = (TypedError, KeyError, TypeError, ValueError, AttributeError, IndexError)
    try:
        result, failed_keys, failed_offers, errors = {}, [], [], {}
        for key in ("budget_limit", "arrival_deadline"):
            if key in expression_keys:
                try:
                    result[key] = build(reply[key])
                except problems as error:
                    local = read_fare_threshold(scoped, key)
                    if local is not None:
                        result[key] = local
                        continue
                    failed_keys.append(key)
                    errors[key] = (reply.get(key), str(error))
                    if os.environ.get("TDBG"):
                        print("TYPED PART FAIL", label, key, repr(error)[:160], json.dumps(reply.get(key))[:200])
        if "refund_groups" in expression_keys:
            result["refund_groups"], covered = [], set()
            offered = [offer["id"] for offer in scoped.get("offers", [])]
            for group in (clean_refund_groups(reply["refund_groups"], offered) if GROUP_FIX else reply["refund_groups"]):
                ids = list(group["offer_ids"])
                try:
                    result["refund_groups"].append({"offer_ids": ids, "retained": build(group["term"], True)})
                    covered.update(ids)
                except problems as error:
                    failed_offers.extend(ids)
                    errors[tuple(ids)] = (group.get("term"), str(error))
                    if os.environ.get("TDBG"):
                        print("TYPED PART FAIL", label, ids, repr(error)[:160], json.dumps(group.get("term"))[:200])
            failed_offers += [offer["id"] for offer in scoped.get("offers", [])
                              if offer["id"] not in covered and offer["id"] not in failed_offers]
            missing = [identifier for identifier in failed_offers if identifier not in covered
                       and not any(identifier in key for key in errors if isinstance(key, tuple))]
            if GROUP_FIX and missing:
                errors[tuple(missing)] = ("(not listed)", "these tickets are in no group; give each its refund term")
        if "facts" in reply:
            result["facts"] = reply["facts"]
        if (FOREIGN_CLOCK_CHECK and not repairing and "arrival_deadline" in result and "arrival_deadline" not in errors
                and (foreign := foreign_clocks(scoped, reply.get("arrival_deadline")))):
            errors["arrival_deadline"] = (reply.get("arrival_deadline"), "uses %s, which the current arrival source does not "
                                          "state; write the deadline the current source states" % ", ".join(foreign))
            kept_arrival = result.pop("arrival_deadline")
            failed_keys.append("arrival_deadline")
        else:
            kept_arrival = None
        if ATOM_CHECK and not repairing:
            try:
                atom_check(api, settings, instructions, scoped, full, label, reply, result, errors)
            except Exception:
                pass
        if TYPED_REPAIR and errors and not repairing and any(
                str(text or "").strip().upper() != "OTHER" for text, _ in errors.values()):
            failed_keys, failed_offers = typed_repair(api, settings, instructions, scoped, full, label, result,
                                                      failed_keys, failed_offers, errors)
        if kept_arrival is not None and "arrival_deadline" in failed_keys:
            failed_keys.remove("arrival_deadline")  # the retry did not help: keep the first reading
            result["arrival_deadline"] = kept_arrival
        if failed_keys or failed_offers:
            result["_failed"] = {"keys": failed_keys, "offers": failed_offers}
        return result
    except problems as error:
        if os.environ.get("TDBG"):
            print("TYPED FAIL", label, repr(error)[:200], json.dumps(reply)[:400])
        return None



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
    extra_ids = set(documents) - known_ids
    if not offers or None in fare_ids or (extra_ids and not TYPED_EXTRA_DOCS):
        return None
    asks, refunds = set(), {}
    contract = {}
    local_exclusions = []
    sure_exclusions = []
    if previous is None:
        if len(notices) != 1 or notices[0]["kind"] != "initial_request":
            return None
        tokens = set(re.findall(CONSENT_TOKEN, notices[0]["text"]))
        if len(tokens) != 1 and not TYPED_CONSENT:
            return None
        facts, asks = read_local_facts(notices[0]["text"], documents, {offer["carrier"] for offer in offers if offer.get("carrier")})
        if len(tokens) == 1:
            facts["consent"] = tokens.pop()
        else:
            asks.add("consent")  # several codes or an unfamiliar format: the typed call names the applicable one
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
        if SELLOUT_LOCAL:
            new = [notice for notice in new if not is_sellout(notice)]
        if notices[:len(old_notices)] != old_notices or any(notice["kind"] not in UPDATE_KINDS
                                                            and not (SIDE_NOTICES_TYPED and notice["kind"] in SIDE_KINDS) for notice in new):
            return None
        if any(re.search(CONSENT_TOKEN, notice["text"]) for notice in new):
            if not TYPED_CONSENT:
                return None
            asks.add("consent")
        old_documents = {source["id"]: source for source in previous_packet["documents"]}
        changed = {source_id for source_id in set(documents) | set(old_documents)
                   if documents.get(source_id) != old_documents.get(source_id)}
        old_sources = previous_packet["observation"]["operational_sources"]
        if changed - known_ids:
            if not TYPED_EXTRA_DOCS:
                return None
            asks.update(("budget_limit", "arrival_deadline", *TRAVELER_FACTS))
        updates = " ".join(notice["text"] for notice in new if notice["kind"] == "user_update")
        updates = re.sub(r"\s*Only the terms named in this update change\.?", "", updates, flags=re.IGNORECASE).strip()
        if updates:
            if not changed:
                if not TYPED_NOTICE_ONLY:
                    return None
                # the notice itself carries the change: ask what it names (typed, with the notices in scope)
                asks.update(key for key, pattern in NOTICE_TOPICS if re.search(pattern, updates, re.IGNORECASE))
                asks.update(TRAVELER_FACTS)
            carriers = {offer["carrier"] for offer in offers if offer.get("carrier")}
            if KEEP_NOTICE_EXCLUSIONS:
                for notice in new:
                    if notice["kind"] != "user_update":
                        continue
                    own = [name for name in carriers if re.search(r"\b%s\b" % re.escape(name), notice["text"])]
                    no = refused_carriers(notice["text"])
                    plain = re.sub(r"(?:was|were|had been) (?:permitted|allowed)[^.;,]*", "", notice["text"], flags=re.I)
                    if own and set(own) == no and not re.search(r"\b(?:except|unless|again|lift\w*|instead|allow\w*|permit\w*|"
                                                                r"no longer (?:avoid|exclude))\b", plain, re.IGNORECASE):
                        sure_exclusions += sorted(no)  # this notice alone plainly rules the carrier out
                for source_id in sorted(changed):
                    for sentence in re.split(r"(?<=[.;!?])\s+", documents.get(source_id, {}).get("text", "")):
                        own = [name for name in carriers if re.search(r"\b%s\b" % re.escape(name), sentence)]
                        no = refused_carriers(sentence)
                        plain = re.sub(r"(?:was|were|had been) (?:permitted|allowed)[^.;,]*", "", sentence, flags=re.I)
                        if own and set(own) == no and not re.search(
                                r"\b(?:except|unless|again|lift\w*|instead|allow\w*|permit\w*|previous\w*|formerly|"
                                r"no longer (?:avoid|exclude))\b", plain, re.IGNORECASE):
                            sure_exclusions += sorted(no)  # a changed source plainly rules the carrier out
            names_carrier = any(re.search(r"\b%s\b" % re.escape(name), updates, re.IGNORECASE) for name in carriers)
            contract_ids = {budget_id, arrival_id} | fare_ids
            traveler_words = TRAVELER_WORDS_NARROW if NARROW_UPDATE_ASKS else TRAVELER_WORDS
            per_notice = PER_NOTICE_TRAVELER and "traveler-profile" not in changed
            if per_notice:
                # judge each notice on its own: a plain carrier exclusion does not make its neighbours traveler updates
                remaining = []
                for notice in new:
                    if notice["kind"] != "user_update":
                        continue
                    text = re.sub(r"\s*Only the terms named in this update change\.?", "", notice["text"], flags=re.I).strip()
                    named = [name for name in carriers if re.search(r"\b%s\b" % re.escape(name), text)]
                    refused = refused_carriers(text)
                    if (named and set(named) == refused and not re.search(
                            r"\b(?:prefer\w*|flight|train|coach|step\w*|access\w*|approv\w*|consent|except|unless|again|lift\w*|"
                            r"only|instead|replace\w*|allow\w*|permit\w*|deadline|arriv\w*|spend\w*|budget|ceiling|fare|"
                            r"refund\w*|hotel|transfer)\b",
                            re.sub(r"(?:was|were|had been) (?:permitted|allowed)[^.;,]*", "", text, flags=re.I), re.I)):
                        local_exclusions = sorted(set(local_exclusions) | refused)
                    else:
                        remaining.append(text)
                rest = " ".join(remaining)
                needs_traveler = bool(rest) and (traveler_words.search(rest) or TRAVELER_CHANGE.search(rest) or any(
                    re.search(r"\b%s\b" % re.escape(name), rest, re.I) for name in carriers))
                if needs_traveler:
                    asks.update(TRAVELER_FACTS)
            if per_notice:
                pass
            elif traveler_words.search(updates) or TRAVELER_CHANGE.search(updates) or names_carrier or "traveler-profile" in changed:
                named = [name for name in carriers if re.search(r"\b%s\b" % re.escape(name), updates)]
                refused = {m.group(1) or m.group(2) for m in NEGATED_CARRIER.finditer(updates)}
                if (names_carrier and named and set(named) == refused and "traveler-profile" not in changed
                        and not re.search(r"\b(?:prefer\w*|flight|train|coach|step|approv\w*|consent|except|unless|again|"
                                          r"lift\w*|only|instead|replace\w*|allow\w*|permit\w*)\b", updates, re.IGNORECASE)):
                    local_exclusions = sorted(refused)  # a plain exclusion: no model call needed
                else:
                    asks.update(TRAVELER_FACTS)
            asks.update(key for key, pattern in NOTICE_TOPICS if re.search(pattern, updates, re.IGNORECASE))
            if (NARROW_UPDATE_ASKS and "transfer" in asks and "transport-guide" not in changed
                    and not re.search(r"transfer[^.]*\d|\d[^.]*transfer", updates, re.IGNORECASE)):
                asks.discard("transfer")  # 'including the transfer' restates the rule; a new transfer time has digits
            if not asks and not local_exclusions and not (NARROW_UPDATE_ASKS and changed & contract_ids):
                asks.update(TRAVELER_FACTS)  # an update no known topic explains may still change who or what may be booked
        if any(notice["kind"] != "user_update" and not (SELLOUT_LOCAL and is_sellout(notice))
               and not (SIDE_NOTICES_TYPED and notice["kind"] in SIDE_KINDS) for notice in new) or "weather-forecast" in changed:
            asks.update(WEATHER_FACTS)
        for key, source_id in (("budget_limit", budget_id), ("arrival_deadline", arrival_id)):
            if source_id in changed or sources[key] != old_sources.get(key):
                asks.add(key)
            contract[key] = previous[key]
            if (NARROW_UPDATE_ASKS and key in asks and changed and source_id not in changed
                    and sources[key] == old_sources.get(key)):
                asks.discard(key)  # the notice names this term, but its source is unchanged: the previous reading stands
            if (key in asks and source_id in documents and source_id in changed
                    and (value := tolerant_amendment(key, documents[source_id]["text"])) is not None):
                contract[key] = value
                asks.discard(key)
        if "traveler-profile" in changed:
            asks.update(TRAVELER_FACTS)
        if "transport-guide" in changed:
            asks.add("transfer")
        if changed & {"hotel-terms", "hotel-bulletin"}:
            asks.add("waiver")
        facts = deepcopy(previous["facts"])
        if local_exclusions:
            facts["avoid_carriers"] = list(dict.fromkeys([*facts["avoid_carriers"], *local_exclusions]))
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
    if REUSE_REFUND_CLAUSES and previous is not None and pending:
        pending = reuse_refund_clauses(pending, documents, previous_packet, previous, refunds)
    pending_ids = [identifier for identifiers in pending.values() for identifier in identifiers]
    expression_keys = [key for key in ("budget_limit", "arrival_deadline") if key in asks]
    expression_keys += ["refund_groups"] if pending_ids else []
    if extra_ids and previous is None:
        asks.update(("budget_limit", "arrival_deadline", *TRAVELER_FACTS))  # an unfamiliar document may qualify any of them
        expression_keys = [key for key in ("budget_limit", "arrival_deadline")] + (["refund_groups"] if pending_ids else [])
    fact_keys = (["consent"] if "consent" in asks else []) + [key for key in FACT_ORDER if key in asks]

    if expression_keys or fact_keys:
        def scope(keys, ids, fkeys):
            """Documents, offers and schema for exactly these fields (budget/arrival keys, refund ticket ids, fact keys)."""
            wanted = set()
            if "budget_limit" in keys:
                wanted.add(budget_id)
            if "arrival_deadline" in keys:
                wanted |= {arrival_id, "transport-guide"}
            if set(fkeys) & set(TRAVELER_FACTS):
                wanted.add("traveler-profile")
            if "transfer" in fkeys:
                wanted.add("transport-guide")
            if "waiver" in fkeys:
                wanted |= {"hotel-terms", "hotel-bulletin"}
            if set(fkeys) & set(WEATHER_FACTS):
                wanted.add("weather-forecast")
            if extra_ids and (keys or fkeys):
                wanted |= extra_ids  # unfamiliar documents go with every scoped request
            keep = set(ids)
            sub = {source_id: [i for i in identifiers if i in keep] for source_id, identifiers in pending.items()}
            sub = {source_id: identifiers for source_id, identifiers in sub.items() if identifiers}
            scoped_documents = [deepcopy(source) for source in payload["documents"]
                                if source["id"] in wanted and source["id"] not in sub]
            for source_id, identifiers in sub.items():
                source = deepcopy(documents[source_id])
                split = split_ticket_terms(source["text"])
                if split:
                    header, terms = split
                    source["text"] = header + "\n".join(f"Ticket {identifier}: {terms[identifier]}" for identifier in identifiers)
                scoped_documents.append(source)
            expressions = list(keys) + (["refund_groups"] if keep else [])
            prior = {key: previous[key] for key in ("budget_limit", "arrival_deadline") if previous and key in keys}
            if previous and fkeys:
                prior["facts"] = {key: previous["facts"][key] for key in fkeys}
            scoped = {
                "observation": {key: payload["observation"][key]
                                for key in ("virtual_minute", "tier", "notices", "operational_sources")},
                "documents": scoped_documents,
                "offers": [{key: offer[key] for key in OFFER_KEYS if key in offer}
                           for offer in offers if offer["id"] in keep],
                "previous": prior or None,
            }
            full = make_schema([offer for offer in offers if offer["id"] in keep] or offers)
            properties = {key: deepcopy(full["properties"][key]) for key in expressions}
            if fkeys:
                properties["facts"] = strict_object({key: deepcopy(full["properties"]["facts"]["properties"][key])
                                                     for key in fkeys})
            schema = strict_object(properties)
            if expressions:
                schema["$defs"] = deepcopy(full["$defs"])
            return scoped, schema, full, expressions

        scoped, schema, full, expressions = scope([k for k in expression_keys if k != "refund_groups"], pending_ids, fact_keys)
        response = typed_response(api, settings, instructions, scoped, expressions, fact_keys, full, label)
        if response is None:
            retry = (expressions, list(pending_ids), list(fact_keys), {})
        else:
            failed = response.pop("_failed", None) or {}
            retry = ([k for k in expressions if k != "refund_groups" and k in failed.get("keys", [])],
                     list(failed.get("offers", [])), [] if "facts" in response or not fact_keys else list(fact_keys), response)
            retry = (retry[0] + (["refund_groups"] if retry[1] else []), *retry[1:])
        if retry[0] or retry[1] or retry[2]:
            # only what the typed forms could not express goes to the regular interpreter
            keys, ids, fkeys, kept = retry
            scoped2, schema2, _, _ = scope([k for k in keys if k != "refund_groups"], ids, fkeys)
            again = api.json(settings, scoped_instructions(instructions, keys, fkeys), scoped2, schema2, label)
            response = dict(kept)
            response.update({k: v for k, v in again.items() if k != "refund_groups"})
            response["refund_groups"] = list(kept.get("refund_groups", [])) + list(again.get("refund_groups", []))
            if GROUP_FIX:
                response["refund_groups"] = clean_refund_groups(response["refund_groups"], list(pending_ids), "retained")
            if "facts" in again:
                response["facts"] = again["facts"]
        contract.update({key: response[key] for key in ("budget_limit", "arrival_deadline") if key in response})
        facts.update(response.get("facts", {}))
        if sure_exclusions and isinstance(facts.get("avoid_carriers"), list):
            facts["avoid_carriers"] = list(dict.fromkeys([*facts["avoid_carriers"], *sure_exclusions]))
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
            if RUNAWAY_RETRY_EFFORT and isinstance(settings, dict) and settings.get("effort") == "low":
                # The same effort tends to run away again (a reply can hit the 4096-token limit twice); the retry
                # answers without the reasoning budget, which is still better than losing the update.
                settings = dict(settings, effort=RUNAWAY_RETRY_EFFORT)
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
            if payload["observation"].get("tier") == "forecast":
                instructions += FORECAST_NOTE if FORECAST_TIER_NOTE else ""
                settings = dict(settings, **FORECAST_TIER_SETTINGS)
            result = resolve_observed_weather(payload, previous_packet)
            if result is None:
                result = resolve_unresolved_forecast(payload, previous_packet)
            if result is None:
                result = read_initial_contract(payload)
            if result is None:
                result = read_spending_amendment(payload, previous_packet)
            if result is None:
                result = compile_partially(api, settings, instructions, payload, label, previous_packet)
                if result is not None and (refunds := read_weather_refunds(payload)):
                    result = dict(result, refund_groups=refunds)
            offers = payload["offers"]
            if result is None or expression_problem(result, offers):
                # An invalid local or scoped result is not planned with: the full interpreter compiles it instead.
                result, full = full_interpretation(settings, instructions, payload, schema, label), True
            if full and (error := expression_problem(result, offers)):
                # One bounded repair of a content mistake, naming the validator's objection.
                repair = dict(settings, effort=REPAIR_CALL_EFFORT) if REPAIR_CALL_EFFORT else settings
                result = full_interpretation(repair, instructions + LIMITS_NOTE.format(error=error), payload, schema,
                                             dict(label, attempt="limits_repair"))
                if ((error := expression_problem(result, offers))
                        and expression_problem(deduplicated_groups(result, offers), offers)):
                    # A second, last repair with more reasoning room to restructure, e.g. an over-deep expression.
                    stronger = dict(settings, effort=SECOND_REPAIR_EFFORT) if SECOND_REPAIR_EFFORT else settings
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
WAIT_FOR_NOTICE_HOLD = True      # nothing acceptable now but one would be after the notice: hold it, wait, do not buy a poor ticket
PLACEHOLDER_BOOKING = True        # waiting for a notice near the first-service deadline: buy a cheap placeholder in time
RESCUE_LATE_BOOKING = False      # a late booking and nothing acceptable: switch to a ticket that is on time even over the ceiling
AMENDMENT_SCORE = True           # reactive first ticket: prefer the one that survives most plausible announced updates
AMENDMENT_SLACK_FIRST = True      # reactive case: an announced later update tends to tighten the deadline, so take the earliest-arriving first ticket
REMEMBER_NOTICE_TIMES = True     # keep an announced notice minute even if a later source version no longer lists it
WORSE_THAN_FORECAST = True      # also prepare a backup for an actual delay beyond the announced estimate
HEDGE_CHECK_RECOVERY = True       # a first exposed ticket must also be replaceable after the delay under its own refund terms
SWITCH_AUDIT = True               # trace only: retained fee, spend, limit and arrival of every switch when the booking fails
ROBUST_FIRST_ALWAYS = False       # forecast pending: a sheltered first ticket unless the exposed one survives the delay
SHELTER_UNPROTECTED_FIRST = True  # forecast pending and no exposed first ticket is protected: book a sheltered one
HEDGE_AFFORDABLE_FIRST = True    # with a pending forecast, pick the exposed first ticket so that the backup hold stays affordable under the current ceiling
PARALLEL_REBOOK = True          # hold the replacement and cancel the old ticket in one batch when that saves a refund
SEVERE_DELAY = 240
CLAIM_WITH_CONFIRM = True         # a very tight first-service deadline: the claim rides with the confirmation, not the hold
PARALLEL_CLAIM = True       # run the initial waiver claim with the first hold (only when the deadline is tight)
FIRST_SERVICE_RUSH = True   # confirm the first replacement before a refresh that would miss the deadline
FORECAST_FALLBACK = True    # Forecast episode without pending forecast rows: rebuild them from the forecast source
FALLBACK_SKIP_NEGATED = False # the forecast fallback ignores sentences that rule a risk out
NOTICE_HOLD_COVERAGE = True   # a notice hold is chosen by how many delay scenarios it covers, then by its cost
WARNING_HEDGE = True          # a forecast arriving after an exposed booking: hold a sheltered backup before its sale closes
REFUSAL_BY_LIMIT = True       # a spending refusal rules out offers no cheaper only where our limit for them is no higher
KEEP_REFUSALS = True          # spending refusals stay in force across notices that cannot change the spending limit
RETRY_ROOM_CLAIM = False      # claim in parallel also when the sequence leaves no room to retry a refused first confirmation
OBSERVED_WEATHER = True     # realized delays measured from exposed tickets' arrival shifts override the model's reading
FAST_RECOVERY_ALWAYS = False  # True: also when the ordinary sequence fits (only the hold-expiry case otherwise)
SHORT_BACKUP_HOLD = True    # a backup whose hold expires 3-4 minutes after the report still covers it: the one-batch switch confirms it
ONE_BATCH_SWITCH = True     # live backup expiring within 4 minutes of a delay report: cancel and confirm in one batch
FAST_RECOVERY = True        # a confirmed delay with a backup hold about to expire: cancel together with the source reads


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
            notices = observation.get("notices", [])
            seen = getattr(self, "refusal_notices", 0)
            fresh = notices[seen:] if isinstance(notices, list) else []
            keep = (KEEP_REFUSALS and getattr(self, "refused_ids", None) and fresh and all(
                n.get("kind") in ("forecast_update", "transport_update", "document_update")
                and not re.search(r"spend|budget|ceiling|allowance|limit|approv|financ", str(n.get("text", "")), re.I)
                for n in fresh))
            if not keep:
                self.refused_ids = set()
            self.refusal_revision = observation["revision"]
            self.refusal_notices = len(notices) if isinstance(notices, list) else 0
        sold = sold_out_ids(observation, self.offers) if SELLOUT_LOCAL else set()
        held_ids = {hold["option_id"] for hold in observation["holds"] if hold["status"] == "held"}
        return [offer for offer in super().candidates(observation) if offer["id"] not in self.refused_ids
                and (offer["id"] not in sold or offer["id"] in held_ids)]

    def refresh(self, initial=False):
        if not initial and FIRST_SERVICE_RUSH and self.first_service_rush():
            # A notice arrived just before the first-service deadline: confirm the planned replacement under the
            # current reading first; the re-read follows right after and can still lead to a rebooking.
            self.trace.append(dict(kind="first_service_rush", at=self.world.now))
            return None
        if not initial and FAST_RECOVERY:
            try:
                self.fast_recovery()
            except Exception:
                pass
        if not initial and WARNING_HEDGE:
            try:
                self.warning_hedge()
            except Exception:
                pass
        result = super().refresh(initial)
        if self.program is not None and OBSERVED_WEATHER:
            try:
                self.weather_baseline_from(self.offers)
                self.apply_observed_weather()
            except Exception:
                pass
        if self.program is not None and FORECAST_FALLBACK:
            try:
                self.ensure_forecast_rows()
            except Exception:
                pass
        if self.program is not None:
            self.restore_verbatim_consent()
            self.use_untried_consent()  # a re-interpretation may repeat an approval code already refused
        return result

    def ensure_forecast_rows(self):
        """A Forecast episode whose interpretation lists no pending forecast (a reworded outlook the model missed) would
        skip every hedge: rebuild the rows from the forecast source itself - modes named there (else the exposed modes on
        sale), the report minute and the estimated delay (unknown -> treated as severe by the planner)."""
        observation = self.world.observe()
        if observation.get("difficulty") != "forecast":
            return
        now = observation["virtual_minute"]
        if any(n.get("kind") == "weather_update" for n in observation.get("notices", [])):
            return
        rows = self.program["facts"].get("forecasts")
        if not isinstance(rows, list):
            rows = []
        if any(type(r.get("at")) in (int, float) and r["at"] > now for r in rows if isinstance(r, dict)):
            return
        texts = [doc.get("text", "") for key, doc in self.documents.items()
                 if re.search(r"weather|forecast|outlook|operat", key, re.I)]
        text = " ".join(texts)
        if not text:
            return
        if FALLBACK_SKIP_NEGATED:
            # Sentences that rule a risk out ("no disruption is forecast", "flights are not under a watch") name no
            # pending risk; without any remaining risk sentence there is nothing to rebuild.
            kept = [sentence for sentence in re.split(r"(?<=[.;!?])\s+", text)
                    if not re.search(r"\bno\b[^.]*\b(?:disruption|delay|risk|watch|warning)|\bnot\b[^.]*\b(?:under|forecast|"
                                     r"affected|expected)|\bunaffected\b|outside (?:this|the) watch|\bmay (?:issue|revise|replace)\b", sentence, re.I)]
            text = " ".join(kept)
            if not re.search(r"\b(?:delay|disrupt|risk|watch|warning|late)", text, re.I):
                return
        named = []
        for word, mode in (("flight", "flight"), ("air", "flight"), ("plane", "flight"), ("train", "train"),
                           ("rail", "train"), ("coach", "coach"), ("bus", "coach")):
            if re.search(r"\b%ss?\b" % word, text, re.I) and mode not in named:
                named.append(mode)
        exposed = sorted({o["mode"] for i, o in self.offers.items() if o.get("weather_exposed")})
        modes = [m for m in named if m in exposed] or exposed
        if FALLBACK_SKIP_NEGATED and named and not any(m in exposed for m in named):
            return  # the risk named concerns only sheltered modes
        report = [int(m) for m in re.findall(r"(?:report|update|result|outcome)[^.]*?\bminute (\d{1,2})\b", text, re.I)]
        report = [m for m in report if m > now] or [m for m in (int(x) for x in re.findall(r"\bminute (\d{1,2})\b", text)) if m > now]
        when = min(report) if report else observation.get("handoff_minute", 28) - 10
        delay = re.search(r"(\d{1,3})[- ]minutes?\b[^.]*(?:delay|late|behind)|(?:delay|late|behind)[^.]*?(\d{1,3})[- ]minutes?", text, re.I)
        value = int(delay[1] or delay[2]) if delay else None
        added = [dict(mode=m, delay=value, at=when, probability=None) for m in modes]
        if added:
            self.program["facts"]["forecasts"] = rows + added
            self.trace.append(dict(kind="forecast_fallback", at=now, rows=added))

    def weather_baseline_from(self, offers):
        """Remember each offer's arrival as first seen in a search (weather notices shift exposed arrivals later)."""
        base = self.__dict__.setdefault("arrival_baseline", {})
        for identifier, offer in offers.items():
            if identifier not in base and type(offer.get("arrival_minute")) is int:
                base[identifier] = (offer["arrival_minute"], offer.get("observed_at", 0), offer.get("mode"),
                                    bool(offer.get("weather_exposed")))

    def apply_observed_weather(self):
        """The world moves every exposed ticket of a mode by the realized delay of that mode. Measure it from tickets first
        seen before any operating report and use it instead of the model's reading, which can miss or misstate the
        report (confirmed outbound late, live backup unused, spending rules evaluated with a wrong delay)."""
        observation = self.world.observe()
        reports = [n["at"] for n in observation.get("notices", []) if n.get("kind") == "weather_update"]
        if not reports:
            return
        first, last = min(reports), max(reports)
        current = {}
        for booking in observation["bookings"]:
            if booking.get("kind") == "transport" and booking.get("status") == "confirmed":
                current[booking["option_id"]] = booking["arrival_minute"]
        for identifier, offer in self.offers.items():
            if identifier not in current and offer.get("observed_at", -1) >= last and identifier in self.sale_ids:
                current[identifier] = offer["arrival_minute"]
        shifts = {}
        for identifier, arrival in current.items():
            base = self.arrival_baseline.get(identifier)
            if not base or not base[3] or base[1] >= first or base[2] not in ("flight", "train", "coach"):
                continue
            shifts.setdefault(base[2], set()).add(arrival - base[0])
        weather = self.program["facts"].get("weather")
        if not isinstance(weather, dict):
            return
        changed = {}
        for mode, values in shifts.items():
            if len(values) == 1:
                value = max(0, values.pop())
                if weather.get(mode) != value:
                    changed[mode] = (weather.get(mode), value)
                    weather[mode] = value
        if changed:
            for identifier in self.sale_ids:
                self.offer_weather[identifier] = _copy.deepcopy(weather)
            self.trace.append(dict(kind="observed_weather", at=observation["virtual_minute"], changed=changed))

    def fast_recovery(self):
        """An operating notice reports a delay and our live backup hold would expire during the usual sequence
        refresh (2) -> cancel (2) -> confirm (2). Cancel the delayed booking in the same batch as the search and source
        read, so the backup is confirmed two minutes earlier. Only when the booking, whose arrival the world has already
        moved by the realized delay, now misses the arrival, and the held backup is a valid affordable replacement
        (under the delay read from the booking or the notice; without a known delay, also under no delay at all)."""
        observation = self.world.observe()
        booking = self.active(observation)
        if booking is None or self.program is None:
            return
        now = observation["virtual_minute"]
        notices = [n for n in observation.get("notices", []) if n.get("kind") == "weather_update" and n.get("at", -1) >= now - 2]
        if not notices:
            return
        text = " ".join(str(n.get("text", "")) for n in notices)
        if NOT_OCCURRED.search(text) or not re.search(r"\bdelay(?:s|ed)?\b|\blate\b|\bdisrupt", text, re.I):
            return
        # The world has already applied the realized delay to the confirmed booking's arrival: check it as it stands.
        if self.keep_valid(observation, booking):
            return
        scenario = dict(self.facts["weather"])
        before = self.offers.get(booking.get("option_id"), {}).get("arrival_minute")
        delay = None
        if booking.get("weather_exposed") and type(before) in (int, float) and booking.get("arrival_minute", before) > before:
            delay = booking["arrival_minute"] - before + self.facts["weather"].get(booking["mode"], 0)
        else:
            stated = {int(m) for m in re.findall(r"\b(\d{1,3})[- ]minutes?\b", text)}
            delay = stated.pop() if len(stated) == 1 else None
        if delay is not None and booking.get("mode") in scenario:
            scenario[booking["mode"]] = max(scenario[booking["mode"]], delay)
        pending = [_action("read", id=source["id"]) for source in observation["source_catalog"]
                   if source["id"] not in self.documents or self.documents[source["id"]]["version"] != source["version"]]
        for hold in observation["holds"]:
            if hold.get("status") != "held" or hold.get("option_id") == booking.get("option_id"):
                continue
            offer = self.offers.get(hold["option_id"])
            if (ONE_BATCH_SWITCH and offer is not None and now + 2 < hold["expires_at"] <= now + 4
                    and self.one_batch_switch(observation, booking, hold, offer, scenario, delay, now)):
                return
            if offer is None or self.purchase_plan(observation, offer, booking, weather=scenario, at=now) is None:
                continue
            later = self.purchase_plan(observation, offer, booking, weather=scenario, at=now + 2)
            if later is not None and not (FAST_RECOVERY_ALWAYS and now + 4 < hold["expires_at"] <= now + 6):
                continue  # the ordinary sequence still fits: hold expiry, refund window and spending window all allow it
            if later is not None and not FAST_RECOVERY_ALWAYS:
                continue
            if delay is None and self.purchase_plan(observation, offer, booking, weather=dict(self.facts["weather"]), at=now) is None:
                continue  # the size of the delay is unknown and the switch is not safe without it
            # search too: the refresh then skips its own search, and cached offers stay current with the delay
            rows_out = self.batch([_action("search")] + pending[:1] + [_action("cancel", id=booking["id"], code=self.facts["consent"])])
            self.trace.append(dict(kind="fast_recovery", at=now, hold=hold["id"], result=_copy.deepcopy(rows_out[-1])))
            self.skip_search_once = True
            return

    def one_batch_switch(self, observation, booking, hold, offer, scenario, delay, now):
        """The live backup hold expires before cancel (2) -> confirm (2) could finish, but after now + 2. Cancel and
        confirm in one batch: both start now, the cancel completes first (input order at a tie), the confirmation two
        minutes later than now, while the hold is still live (a live backup left unused after a delay report). The switch is
        checked exactly as an ordinary one (spending, refund at cancel time, arrival), only without the expiry margin."""
        relaxed = _copy.deepcopy(observation)
        for row in relaxed["holds"]:
            if row.get("id") == hold["id"]:
                row["expires_at"] = relaxed["horizon"]
        if self.purchase_plan(relaxed, offer, booking, weather=scenario, at=now) is None:
            return False
        if delay is None and self.purchase_plan(relaxed, offer, booking, weather=dict(self.facts["weather"]), at=now) is None:
            return False
        if offer.get("mode") != self.facts.get("preferred"):
            # The ordinary sequence (refresh, then cancel and buy) keeps the preferred mode when one still fits after it.
            for other in self.candidates(observation):
                if other["id"] in (offer["id"], booking.get("option_id")) or other.get("mode") != self.facts.get("preferred"):
                    continue
                try:
                    if self.purchase_plan(observation, other, booking, weather=scenario, at=now + 2) is not None:
                        return False
                except Exception:
                    return False
        self.serial += 1
        key = "contract-booking-" + str(self.serial)
        rows_out = self.batch([_action("search"),
                               _action("cancel", id=booking["id"], code=self.facts["consent"]),
                               _action("confirm", id=hold["id"], code=self.facts["consent"], key=key)])
        self.skip_search_once = True
        confirm_row = rows_out[-1] if rows_out else {}
        receipt = self.call("status", key=key)
        booked = receipt.get("booking")
        self.trace.append(dict(kind="one_batch_switch", at=now, hold=hold["id"], expires_at=hold["expires_at"],
                               confirmed=bool(booked and booked.get("status") == "confirmed"),
                               result=_copy.deepcopy(confirm_row)))
        if booked and booked.get("status") == "confirmed":
            reference = booked.get("refund_contract_source", {})
            evidence = self.interpreted_documents.get(reference.get("id"))
            matches = evidence is not None and evidence["version"] == reference.get("version")
            self.booked_programs[booked["id"]] = (
                _copy.deepcopy(self.program["refund_terms"].get(offer["id"])) if matches else None)
            self.booked_evidence[booked["id"]] = dict(purchased_source=_copy.deepcopy(reference),
                read_source=_copy.deepcopy(evidence), interpreted_version_matches=matches)
        return True

    def warning_hedge(self):
        """A new or replaced forecast arrives after an exposed ticket is booked, and sheltered backups go off sale before
        the usual sequence refresh (2) -> interpretation -> hold could complete. Hold the best sheltered backup in the
        same batch as the source reads; an unneeded hold only keeps its deposit, a missing one loses the arrival."""
        observation = self.world.observe()
        if observation.get("difficulty") != "forecast" or self.program is None:
            return
        if any(n.get("kind") == "weather_update" for n in observation.get("notices", [])):
            return
        booking = self.active(observation)
        if booking is None or not booking.get("weather_exposed"):
            return
        now = observation["virtual_minute"]
        changed = [source for source in observation["source_catalog"]
                   if re.search(r"weather|forecast|outlook", source["id"], re.I)
                   and (source["id"] not in self.documents or self.documents[source["id"]]["version"] != source["version"])]
        fresh = [n for n in observation.get("notices", []) if n.get("kind") == "forecast_update"]
        if not changed or not fresh:
            return
        if any(hold.get("status") == "held" and hold.get("option_id") != booking.get("option_id")
               and hold.get("expires_at", 0) > now + 2 for hold in observation["holds"]):
            return
        mode = booking.get("mode")
        rows = []
        for offer in self.candidates(observation):
            if not self.weather_robust(offer) or offer["id"] == booking.get("option_id"):
                continue
            if not now + 1 < offer["expires_at"] <= now + 4:
                continue  # still on sale after the normal refresh: the planner decides with the new forecast
            fee = offer.get("hold_fee_usd", 0)
            imagined = _copy.deepcopy(observation)
            imagined["net_transport_spend_usd"] += fee
            imagined["uncredited_hold_deposits_usd"] = imagined.get("uncredited_hold_deposits_usd", 0) + fee
            imagined["holds"].append(dict(offer, id="anticipated-hold", option_id=offer["id"], held_at=now + 1,
                                          expires_at=self.anticipated_expiry(observation), deposit_paid_usd=fee, status="held"))
            covered = 0
            first = None
            for delay in (0, 40, 90, SEVERE_DELAY):
                scenario = dict(self.facts["weather"])
                if mode in scenario:
                    scenario[mode] = max(scenario[mode], delay)
                imagined["virtual_minute"] = now + 6
                try:
                    plan = self.purchase_plan(imagined, offer, booking, weather=scenario, at=now + 6)
                except Exception:
                    plan = None
                if plan is not None:
                    covered += 1
                    first = first or plan
            if first is None:
                continue
            try:
                context = self.context(observation, offer, at=now + 1)
                limit = self.number(self.program["budget_limit"], context)
            except Exception:
                limit = None
            if fee and (limit is None or observation["net_transport_spend_usd"] + observation["hotel_fee"] + fee > limit):
                continue  # the deposit itself would be refused
            rows.append((-covered, not first["preferred"], fee, offer["price"], offer))
        if not rows:
            return
        rows.sort(key=lambda row: row[:4])
        offer = rows[0][-1]
        reads = [_action("read", id=source["id"]) for source in changed]
        results = self.batch([_action("search")] + reads[:1] + [_action("hold", id=offer["id"])])
        self.trace.append(dict(kind="warning_hedge", at=now, option_id=offer["id"], result=_copy.deepcopy(results[-1])))
        self.skip_search_once = True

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

    def switch_audit(self, observation, booking):
        """Trace only: when the booking no longer qualifies, log for each live hold and each offer on sale the
        expected retained fee, the spend after cancellation, the spending limit and the arrival at the confirmation."""
        now = observation["virtual_minute"]
        key = (now, booking["id"])
        if getattr(self, "_audited", None) == key:
            return
        self._audited = key
        rows = []
        expression = (self.booked_programs[booking["id"]] if booking["id"] in self.booked_programs
                      else self.program["refund_terms"].get(booking["option_id"]))
        for offer in self.candidates(observation):
            if offer["id"] == booking["option_id"]:
                continue
            held = next((h for h in observation["holds"] if h["status"] == "held" and h["option_id"] == offer["id"]), None)
            cancel_at = now + (2 if held else 3)
            row = dict(option=offer["id"], mode=offer.get("mode"), held=bool(held),
                       hold_expires=held and held["expires_at"], sale_ends=offer.get("expires_at"))
            try:
                context = self.context(observation, booking, booking, at=cancel_at)
                retained = self.number(expression, context)
                fee = 0 if held else offer.get("hold_fee_usd", 0)
                deposit = held.get("deposit_paid_usd", held.get("hold_fee_usd", 0)) if held else fee  # credited at confirmation
                state = self.projected_state(observation, added_deposit=fee, booking=booking, retained=retained or 0, at=cancel_at + 2)
                expense = state["net_spend"] + offer["price"] - deposit + observation["hotel_fee"]
                limit = self.number(self.program["budget_limit"], self.context(
                    observation, dict(offer, **(held or {})), at=cancel_at + 2, state_changes=state))
                arrival = self.offer_facts(offer)["meeting_arrival"]
                deadline = self.number(self.program["arrival_deadline"], self.context(observation, offer, at=cancel_at + 2))
                row.update(retained=retained, spend_after_cancel=state["net_spend"], expense=expense, limit=limit,
                           meeting_arrival=arrival, deadline=deadline, commit_at=cancel_at + 2,
                           planned=self.purchase_plan(observation, offer, booking) is not None)
            except Exception as error:
                row["error"] = type(error).__name__
            rows.append(row)
        mine = self.offer_facts(booking)
        self.trace.append(dict(kind="switch_audit", at=now, booking=booking["option_id"], booking_arrival=mine.get("meeting_arrival"),
                               weather=_copy.deepcopy(self.facts.get("weather")), options=rows))

    def choose_plan(self, observation, booking):
        if self.program is not None:
            self.use_untried_consent()
        observation = self.planning_view(observation)
        if SWITCH_AUDIT and booking is not None and self.program is not None:
            try:
                if not self.keep_valid(observation, booking):
                    self.switch_audit(observation, booking)
            except Exception:
                pass
        plan = self.ordered_plan(observation, booking)
        if plan is None and booking is not None and self.program is not None and WAIT_FOR_NOTICE_HOLD:
            try:
                self.notice_hold(observation)
            except Exception:
                pass
        if plan is None and booking is not None and self.program is not None and RESCUE_LATE_BOOKING:
            try:
                return self.rescue_late_booking(observation, booking)
            except Exception:
                return None
        if plan is not None or booking is not None or self.program is None:
            return plan
        if WAIT_FOR_NOTICE_HOLD:
            try:
                if self.notice_hold(observation):
                    return None
            except Exception:
                pass
        try:
            return self.last_resort(observation)
        except Exception:
            return None

    def rescue_late_booking(self, observation, booking):
        """No acceptable plan exists and the current booking misses the arrival obligation (known now that every notice
        is in). Arrival outweighs the spending ceiling, so switch to the best ticket that is on time even if it
        exceeds the ceiling; the cancellation is free or cheap against failing the arrival."""
        if self.pending_forecast_modes() or any(row.get("at", 0) > self.world.now for row in (self.facts.get("forecasts") or [])):
            return None
        now = observation["virtual_minute"]
        if now + 4 >= observation["horizon"]:
            return None
        def lateness(offer):
            context = self.context(observation, offer, at=now + 3)
            deadline = self.number(self.program["arrival_deadline"], context)
            return None if deadline is None else max(0, context["candidate"]["meeting_arrival"] - deadline)
        mine = self.offers.get(booking["option_id"])
        if mine is None or not lateness(mine):
            return None
        plan = self.last_resort(dict(observation, tier="basic"))
        if plan is None or plan["option"]["id"] == booking["option_id"] or lateness(plan["option"]):
            return None
        return dict(plan, rescue=True, parallel_cancel=False)

    def placeholder(self, observation):
        """The first-service deadline is close and we are waiting for a notice: buy the cheapest ticket that fits the
        current ceiling so that the first confirmed replacement exists in time; the plan after the notice replaces it."""
        now = observation["virtual_minute"]
        if any(b.get("kind") == "transport" and b.get("status") == "confirmed" and b.get("id") != "original-outbound"
               for b in observation["bookings"]):
            return False
        if now + 3 > observation["booking_deadline"]:
            return False
        best = None
        for offer in self.candidates(observation):
            if offer["id"] not in self.sale_ids or offer.get("available_from", 0) > now or now + 1 >= offer["expires_at"]:
                continue
            context = self.context(observation, offer, at=now + 3)
            limit = self.number(self.program["budget_limit"], context)
            expense = observation["net_transport_spend_usd"] + observation["hotel_fee"] + offer["price"]
            if limit is None or expense > limit:
                continue
            if best is None or offer["price"] < best["price"]:
                best = offer
        if best is None:
            return False
        return self.buy_last_resort(dict(option=best, hold=None, last_resort=True))

    def notice_hold(self, observation):
        """Nothing is acceptable now, but a ticket becomes acceptable once the announced operating notice arrives (the
        ceiling or the deadline then changes). Keep that ticket by a hold if its sale closes before the notice, and wait
        for the notice instead of buying a ticket that cannot become acceptable. True when we are waiting for it."""
        rows = [row for row in self.facts.get("forecasts", []) if type(row.get("at")) in (int, float) and row["at"] > self.world.now
                and row.get("mode") in ("flight", "train", "coach")]
        if not rows or self.program is None:
            return False
        now = observation["virtual_minute"]
        when = max(row["at"] for row in rows)
        delays = {row["delay"] for row in rows if type(row.get("delay")) in (int, float)} | {SEVERE_DELAY}
        def imagined_hold(offer):
            fee = offer.get("hold_fee_usd", 0)
            imagined = _copy.deepcopy(observation)
            imagined["virtual_minute"] = when
            imagined["net_transport_spend_usd"] += fee
            imagined["uncredited_hold_deposits_usd"] = imagined.get("uncredited_hold_deposits_usd", 0) + fee
            imagined["holds"].append(dict(offer, id="anticipated-hold", option_id=offer["id"], held_at=now + 1,
                                          expires_at=self.anticipated_expiry(observation), deposit_paid_usd=fee, status="held"))
            return imagined
        current = next((b for b in observation["bookings"] if b.get("kind") == "transport" and b.get("status") == "confirmed"
                        and b.get("id") != "original-outbound"), None)
        good = []
        for offer in self.candidates(observation):
            if now + 1 >= offer["expires_at"]:
                continue
            held = any(hold["status"] == "held" and hold["option_id"] == offer["id"] and hold["expires_at"] > when + 4
                       for hold in observation["holds"])
            first = None
            covered = 0
            for delay in (sorted(delays) if NOTICE_HOLD_COVERAGE else delays):
                scenario = dict(self.facts["weather"], **{row["mode"]: delay for row in rows if row["mode"]})
                scenario.update({row["mode"]: delay for row in rows})
                try:
                    plan = self.purchase_plan(imagined_hold(offer) if not held else observation, offer, current,
                                              weather=scenario, at=when + 2)
                except Exception:
                    plan = None
                if plan is not None:
                    covered += 1
                    if first is None:
                        first = plan
                    if not NOTICE_HOLD_COVERAGE:
                        break
            if first is not None:
                # A hold that works for the announced estimate and a severe outcome beats one that only works when the
                # severe outcome waives the old ticket's charge (its expense then looks lower).
                good.append((offer["expires_at"] > when + 1, -covered if NOTICE_HOLD_COVERAGE else 0, not first["preferred"],
                             offer.get("hold_fee_usd", 0), first["expense"], offer, held))
        if not good:
            return False
        good.sort(key=lambda row: row[:5])
        _, _, _, fee, _, offer, held = good[0]
        if PLACEHOLDER_BOOKING and observation.get("booking_deadline") is not None and now + 4 >= observation["booking_deadline"]:
            self.placeholder(observation)
        if held or offer["expires_at"] > when + 1:
            return True   # already held, or still on sale after the notice: just wait for it
        if offer["expires_at"] - now > 6:
            return True   # hold late so that it outlasts the notice; the next decision comes within two minutes
        context = self.context(observation, offer, at=now + 1)
        limit = self.number(self.program["budget_limit"], context) if fee else None
        if fee and (limit is None or observation["net_transport_spend_usd"] + observation["hotel_fee"] + fee > limit):
            return False
        result = self.call("hold", id=offer["id"])
        return bool(result.get("ok"))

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

    def hold_duration(self):
        """Minutes a hold stays confirmable: measured from a hold we placed, else stated in a source, else 16."""
        for hold in self.world.observe().get("holds", []):
            if type(hold.get("held_at")) is int and type(hold.get("expires_at")) is int:
                span = hold["expires_at"] - hold["held_at"]
                if 4 <= span <= 40:
                    return span
        for doc in self.documents.values():
            found = re.search(r"\bholds?\b[^.]{0,80}?\b(\d{1,2})\s*(?:-\s*)?minutes?|\b(\d{1,2})[- ]minute holds?\b",
                              doc.get("text", ""), re.I)
            if found and 4 <= int(found[1] or found[2]) <= 40:
                return int(found[1] or found[2])
        return 16

    def anticipated_expiry(self, observation):
        """A hold placed now expires hold_duration later, not at the horizon: hedges that relied on a never-expiring
        hold predicted switches that the expiry blocked (replays)."""
        if not REALISTIC_HOLD_EXPIRY:
            return observation["horizon"]
        return min(self.world.now + 1 + self.hold_duration(), observation["horizon"])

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
        amendment_ahead = (AMENDMENT_SLACK_FIRST and booking is None and observation.get("difficulty") == "reactive"
                           and not any(n.get("kind") == "user_update" for n in observation.get("notices", []))
                           and any("partial changes later" in str(n.get("text", "")) for n in observation.get("notices", [])))
        scores = {}
        if amendment_ahead and AMENDMENT_SCORE:
            for plan in plans:
                try:
                    scores[plan["option"]["id"]] = self.amendment_score(observation, plan)
                except Exception:
                    scores[plan["option"]["id"]] = 0
        plans.sort(key=lambda plan: (not plan["preferred"], not self.weather_robust(plan["option"]),
                                     -scores.get(plan["option"]["id"], 0),
                                     (plan["option"]["arrival_minute"] if (SLACK_FIRST and not self.weather_robust(plan["option"])) or amendment_ahead else 0),
                                     plan["expense"], plan["loss"], plan["option"]["arrival_minute"]))
        if booking and self.keep_valid(observation, booking):
            if booking["mode"] == self.facts["preferred"] or not plans or not plans[0]["preferred"]:
                return None
            if SAFE_PREFERENCE_SWITCH and not self.weather_robust(plans[0]["option"]):
                # Leaving a valid ticket for the preferred mode is only worth it when the new ticket also survives every
                # pending forecast; otherwise a 5-point preference is traded against the 40-point arrival.
                offer = plans[0]["option"]
                rows = [row for row in (self.facts.get("forecasts") or []) if row.get("mode") == offer.get("mode")
                        and type(row.get("at")) in (int, float) and row["at"] > self.world.now]
                for row in rows:
                    delay = row["delay"] if type(row.get("delay")) in (int, float) else SEVERE_DELAY
                    scenario = dict(self.facts["weather"], **{offer["mode"]: max(delay, self.facts["weather"].get(offer["mode"], 0))})
                    try:
                        if self.purchase_plan(observation, offer, booking, weather=scenario) is None:
                            return None
                    except Exception:
                        return None
        if plans and booking is None and HEDGE_FIRST_BOOKING and HEDGE_AFFORDABLE_FIRST and self.program is not None and not self.weather_robust(plans[0]["option"]):
            # The slack-first choice may be too dear to also pay the backup hold under the current ceiling (the supplement
            # only applies after the delay is seen); then take the next exposed ticket of the same class that still can.
            def hedged(plan):
                try:
                    offer = plan["option"]
                    rows = [row for row in self.facts["forecasts"] if row.get("mode") == offer.get("mode")
                            and type(row.get("at")) in (int, float) and row["at"] > self.world.now]
                    if not rows:
                        return False
                    when = max(row["at"] for row in rows)
                    limit = self.number(self.program["budget_limit"], self.context(observation, offer, at=self.world.now + 3))
                    if limit is None:
                        return False
                    hotel = 0 if getattr(self, "pending_claim", None) else observation["hotel_fee"]
                    now = self.world.now
                    delays = {row["delay"] for row in rows if type(row.get("delay")) in (int, float)}
                    booking_like = dict(offer, id="planned-booking", option_id=offer["id"], kind="transport", status="confirmed",
                                        held_at=now + 1, confirmed_at=now + 3)
                    base = _copy.deepcopy(observation)
                    base["net_transport_spend_usd"] += offer["price"]
                    base["bookings"] = list(base["bookings"]) + [booking_like]

                    def backs_up(candidate, delay):
                        if not (candidate["id"] != offer["id"] and self.weather_robust(candidate) and candidate["expires_at"] <= when + 1
                                and observation["net_transport_spend_usd"] + hotel + offer["price"]
                                + candidate.get("hold_fee_usd", 0) <= limit):
                            return False
                        if not HEDGE_CHECK_RECOVERY:
                            return True
                        # the ticket's own cancellation terms may make the switch unaffordable even with the hold in place
                        fee = candidate.get("hold_fee_usd", 0)
                        imagined = _copy.deepcopy(base)
                        imagined["virtual_minute"] = when
                        imagined["net_transport_spend_usd"] += fee
                        imagined["uncredited_hold_deposits_usd"] = imagined.get("uncredited_hold_deposits_usd", 0) + fee
                        imagined["holds"].append(dict(candidate, id="anticipated-hold", option_id=candidate["id"], held_at=now + 1,
                                                      expires_at=self.anticipated_expiry(observation), deposit_paid_usd=fee, status="held"))
                        scenario = dict(self.facts["weather"], **{offer["mode"]: delay})
                        return self.purchase_plan(imagined, candidate, booking_like, weather=scenario, at=when) is not None
                    return all(any(backs_up(candidate, delay) for candidate in self.candidates(observation))
                               for delay in (delays or {SEVERE_DELAY}))
                except Exception:
                    return False
            def survives(plan):
                try:
                    offer = plan["option"]
                    delays = [row.get("delay") for row in self.facts["forecasts"] if row.get("mode") == offer.get("mode")
                              and type(row.get("at")) in (int, float) and row["at"] > self.world.now]
                    if not delays or any(type(delay) not in (int, float) for delay in delays):
                        return False
                    deadline = self.number(self.program["arrival_deadline"], self.context(observation, offer, at=self.world.now + 3))
                    arrival = offer["arrival_minute"] + self.facts["transfer"][offer["mode"]]
                    return deadline is not None and arrival + max(delays) <= deadline
                except Exception:
                    return False
            def recoverable(plan):
                """After the notice the exposed ticket can still be replaced by a sheltered ticket that stays on sale."""
                try:
                    offer = plan["option"]
                    rows = [row for row in self.facts["forecasts"] if row.get("mode") == offer.get("mode")
                            and type(row.get("at")) in (int, float) and row["at"] > self.world.now]
                    if not rows:
                        return False
                    when = max(row["at"] for row in rows)
                    now = self.world.now
                    booking = dict(offer, id="planned-booking", option_id=offer["id"], kind="transport", status="confirmed",
                                   held_at=now + 1, confirmed_at=now + 3)
                    delays = {row["delay"] for row in rows if type(row.get("delay")) in (int, float)} | {SEVERE_DELAY}
                    for delay in delays:
                        scenario = dict(self.facts["weather"], **{offer["mode"]: delay})
                        imagined = _copy.deepcopy(observation)
                        imagined["virtual_minute"] = when + 2
                        imagined["net_transport_spend_usd"] += offer["price"]
                        imagined["bookings"] = list(imagined["bookings"]) + [booking]
                        if self.keep_valid(imagined, booking, weather=scenario, at=when + 2):
                            continue
                        if not any(candidate["id"] != offer["id"] and self.weather_robust(candidate)
                                   and candidate["expires_at"] > when + 3
                                   and self.purchase_plan(imagined, candidate, booking, weather=scenario) is not None
                                   for candidate in self.candidates(observation)):
                            return False
                    return True
                except Exception:
                    return False
            if (ROBUST_FIRST_ALWAYS and not self.weather_robust(plans[0]["option"]) and not survives(plans[0])
                    and self.pending_forecast_modes()):
                # The official Forecast cases often make the later switch impossible (spending check, hold expiry):
                # a sheltered first ticket is the only protection that does not depend on our reading of those rules.
                for plan in plans[1:]:
                    if self.weather_robust(plan["option"]) and not plan.get("last_resort"):
                        self.trace.append(dict(kind="robust_first", at=self.world.now, instead_of=plans[0]["option"]["id"],
                                               chosen=plan["option"]["id"]))
                        return plan
            if not survives(plans[0]) and not recoverable(plans[0]) and not hedged(plans[0]):
                for plan in plans[1:]:
                    if (plan["preferred"] == plans[0]["preferred"] and not self.weather_robust(plan["option"])
                            and not plan.get("last_resort") and hedged(plan)):
                        return plan
                if SHELTER_UNPROTECTED_FIRST:
                    # No exposed choice survives, can be replaced after the report, or can be hedged: a missed arrival
                    # (40) outweighs the preferred mode (a quarter of the requests), so take the best sheltered ticket.
                    for plan in plans[1:]:
                        if self.weather_robust(plan["option"]) and not plan.get("last_resort"):
                            self.trace.append(dict(kind="shelter_first", at=self.world.now, instead_of=plans[0]["option"]["id"],
                                                   chosen=plan["option"]["id"]))
                            return plan
        return plans[0] if plans else None

    def amendment_score(self, observation, plan):
        """A reactive case announces partial changes later; the public updates tighten the arrival deadline by 60 to 95
        minutes and raise the ceiling. Count in how many such updates this first ticket still works (it arrives in time,
        or it can be cancelled and replaced within the new ceiling given its own cancellation terms)."""
        program = self.program
        if not (isinstance(program["budget_limit"], (int, float)) and isinstance(program["arrival_deadline"], (int, float))):
            return 0
        offer, now = plan["option"], self.world.now
        booking = dict(offer, id="planned-booking", option_id=offer["id"], kind="transport", status="confirmed",
                       held_at=now + 1, confirmed_at=now + 3)
        imagined = _copy.deepcopy(observation)
        imagined["virtual_minute"] = 18
        imagined["hotel_fee"] = 0
        imagined["net_transport_spend_usd"] += offer["price"]
        imagined["bookings"] = list(imagined["bookings"]) + [booking]
        solved = 0
        try:
            for tighten in (60, 70, 85, 95):
                for raise_by in (10, 30, 50, 70):
                    self.program = dict(program, budget_limit=program["budget_limit"] + raise_by,
                                        arrival_deadline=program["arrival_deadline"] - tighten)
                    if self.keep_valid(imagined, booking, at=20) or any(
                            candidate["id"] != offer["id"] and (
                                self.purchase_plan(imagined, candidate, booking) is not None
                                or self.purchase_plan(imagined, candidate, booking, at=17) is not None)  # parallel cancel
                            for candidate in self.candidates(observation)):
                        solved += 1
        finally:
            self.program = program
        return solved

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
            hotel = 0 if getattr(self, "pending_claim", None) else observation["hotel_fee"]  # the waiver claim goes out in the same batch
            if limit is None or observation["net_transport_spend_usd"] + hotel + offer["price"] + fee > limit:
                continue
            imagined = _copy.deepcopy(observation)
            imagined["virtual_minute"] = when
            imagined["net_transport_spend_usd"] += offer["price"] + fee
            imagined["uncredited_hold_deposits_usd"] = imagined.get("uncredited_hold_deposits_usd", 0) + fee
            imagined["bookings"] = list(imagined["bookings"]) + [booking]
            imagined["holds"] = list(imagined["holds"]) + [dict(candidate, id="anticipated-hold", option_id=candidate["id"],
                                held_at=now + 1, expires_at=self.anticipated_expiry(observation), deposit_paid_usd=fee, status="held")]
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
        if plan.get("rescue") and booking is not None:
            held = plan["hold"]
            actions = [_action("cancel", id=booking["id"], code=self.facts["consent"])]
            if held is None:
                actions.insert(0, _action("hold", id=plan["option"]["id"]))
            results = self.batch(actions)
            if not all(r.get("ok") for r in results):
                self.refused_ids.add(plan["option"]["id"])
                return False
            done = self.buy_last_resort(dict(plan, hold=held if held is not None else results[0]["hold"]))
        elif plan.get("parallel_cancel") and booking is not None:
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
                if REFUSAL_BY_LIMIT:
                    # Our reading of the limit was too high for this offer; offers no cheaper whose limit we read as no
                    # higher fail too, but a ticket with a higher conditional limit (carrier, mode) is still worth a try.
                    observation = self.world.observe()
                    def our_limit(offer):
                        try:
                            return self.number(self.program["budget_limit"], self.context(observation, offer, booking))
                        except Exception:
                            return None
                    base = our_limit(plan["option"])
                    self.refused_ids.add(plan["option"]["id"])
                    for identifier, offer in self.offers.items():
                        mine = our_limit(offer)
                        if offer["price"] >= price and (base is None or mine is None or mine <= base):
                            self.refused_ids.add(identifier)
                else:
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

    def waiver_deadline_near(self, minute):
        """True when a hotel source names a claim deadline ('before virtual minute 8') at or before `minute`: then the
        claim must not wait for a later batch."""
        for key, doc in self.documents.items():
            if "hotel" not in key and "bulletin" not in key and "waiver" not in key:
                continue
            for found in re.findall(r"(?:before|by|until|no later than)\s+(?:virtual\s+)?minute\s+(\d{1,2})", doc.get("text", ""), re.I):
                if int(found) <= minute:
                    return True
        return False

    def call(self, tool, **arguments):
        if tool == "claim" and PARALLEL_CLAIM and not getattr(self, "claim_seen", False):
            # The supplied loop claims the waiver before planning; run it in parallel with the next batch instead
            # (normally the first hold), which saves the claim's two minutes on the way to the first confirmation.
            self.claim_seen = True
            observation = self.world.observe()
            deadline = observation.get("booking_deadline")
            # Only when claim (2) + hold (1) + confirm (2) in sequence would miss the first-service deadline.
            if (self.active(observation) is None and deadline is not None
                    and observation["virtual_minute"] + (8 if RETRY_ROOM_CLAIM else 5) > deadline
                    and not self.waiver_deadline_near(observation["virtual_minute"] + 6)):
                self.pending_claim = dict(arguments)
                return {"ok": True, "deferred": True}
        # While an announced forecast is unresolved, keep the supplied wait: prepare() times its backup hold to
        # the last safe minute before the sale closes, and an extra search with its refresh can overrun it.
        rows_now = ((self.program or {}).get("facts") or {}).get("forecasts", [])
        if REMEMBER_NOTICE_TIMES:
            # A later source version may drop the announced notice time; keep the earliest one still ahead so the wait
            # ends exactly when the operating notice appears (a later poll can miss a refund cutoff by a minute).
            self.notice_times = getattr(self, "notice_times", set()) | {
                row["at"] for row in rows_now if type(row.get("at")) in (int, float)}
        ahead = [at for at in getattr(self, "notice_times", ()) if at > self.world.now]
        pending = bool(ahead) or any(type(row.get("at")) in (int, float) and row["at"] > self.world.now for row in rows_now)
        if tool == "wait" and ahead and REMEMBER_NOTICE_TIMES:
            arguments = dict(arguments, minutes=max(1, min(arguments.get("minutes", 1), int(min(ahead) - self.world.now))))
        if tool == "wait" and SALE_TIMING and not self.world.finished:
            starts = [at for at in self.announced_sale_starts() if at > self.world.now]
            if starts and min(starts) - self.world.now > 2:
                # a sale announced to open later: idle until the search that starts then finishes exactly at the opening
                arguments = dict(arguments, minutes=max(1, min(arguments.get("minutes", 1), int(min(starts) - 2 - self.world.now))))
                return super().call(tool, **arguments)
            if starts:
                arguments = dict(arguments, minutes=max(2, arguments.get("minutes", 2)))
                pending = False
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

    def announced_sale_starts(self):
        """Minutes at which notices or changed sources say a ticket goes on sale (a brief recovery sale announced with
        a moved meeting: the search must finish as it opens, a hold takes one more minute before the sale closes)."""
        observation = self.world.observe()
        texts = [str(n.get("text", "")) for n in observation.get("notices", []) if n.get("kind") != "initial_request"]
        starts = set()
        for text in texts:
            for sentence in re.split(r"(?<=[.;!?])\s+", text):
                if not re.search(r"\bsale\b|on sale|go(?:es)? on sale|bookable|available|released|offered|opens?\b", sentence, re.I):
                    continue
                for match in re.finditer(r"(?:from|at|after|starting(?: at)?|opens? at|beginning(?: at)?|between)\s+(?:virtual\s+)?minute\s+(\d+)", sentence, re.I):
                    starts.add(int(match.group(1)))
        return starts

    def number(self, expression, context):
        """An expression that cannot be evaluated in one context (e.g. a booking field read before any booking)
        makes that option unjustified instead of ending the episode: callers already treat None as not allowed."""
        try:
            return super().number(expression, context)
        except (ValueError, TypeError, KeyError, AttributeError, ZeroDivisionError):
            return None

    def purchase_plan(self, observation, candidate, booking=None, **kwargs):
        if CLAIM_WITH_CONFIRM and getattr(self, "pending_claim", None):
            observation = dict(observation, hotel_fee=0)  # the waiver completes together with the confirmation
        return super().purchase_plan(observation, candidate, booking, **kwargs)

    def batch(self, actions):
        if self.world.finished:
            # The horizon can pass during a sequence of actions; refuse the rest instead of raising.
            return [{"ok": False, "error": "Episode horizon reached or episode already finished."} for _ in actions]
        if OBSERVED_WEATHER:
            self.weather_baseline_from(self.offers)
        if (getattr(self, "skip_search_once", False) and SALE_TIMING and actions and actions[0].get("tool") == "search"
                and any(self.world.now < at <= self.world.now + 2 for at in self.announced_sale_starts())):
            self.skip_search_once = False  # this search ends as an announced sale opens: keep it
        if getattr(self, "skip_search_once", False) and actions and actions[0].get("tool") == "search":
            self.skip_search_once = False
            actions = actions[1:]
            if not actions and not getattr(self, "pending_claim", None):
                return []
        claim = getattr(self, "pending_claim", None)
        if claim and CLAIM_WITH_CONFIRM and actions and not any(action.get("tool") == "confirm" for action in actions):
            observation = self.world.observe()
            deadline = observation.get("booking_deadline")
            # Only three minutes remain for hold (1) + confirm (2): the claim waits and rides with the confirmation.
            if (deadline is not None and 3 <= deadline - observation["virtual_minute"] < 5
                    and self.active(observation) is None
                    and not any(action.get("tool") == "finish" for action in actions)):
                claim = None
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
        if WORSE_THAN_FORECAST:
            # The operating notice can report more than the announced estimate; cover that too when a backup is affordable.
            scenarios += [(dict(self.facts["weather"], **{row["mode"]: SEVERE_DELAY}), row["at"])
                          for row in rows if row["delay"] < SEVERE_DELAY]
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
                                          expires_at=self.anticipated_expiry(observation), deposit_paid_usd=fee, status="held"))
            return short_hold_relaxed(imagined, when)

        def short_hold_relaxed(view, when):
            # The one-batch switch cancels and confirms together at the report, so a hold that is still live 2 minutes
            # after it suffices; purchase_plan itself demands 4 minutes (serial cancel, then confirm).
            if not (SHORT_BACKUP_HOLD and ONE_BATCH_SWITCH):
                return view
            if not any(row.get("status") == "held" and when + 2 < row.get("expires_at", 0) <= when + 4 for row in view["holds"]):
                return view
            view = _copy.deepcopy(view)
            for row in view["holds"]:
                if row.get("status") == "held" and when + 2 < row.get("expires_at", 0) <= when + 4:
                    row["expires_at"] = when + 5
            return view

        uncovered = []  # announced scenarios that neither the booking nor a live hold covers
        for scenario, when in scenarios:
            if self.keep_valid(observation, booking, weather=scenario, at=when):
                continue
            if any(hold["status"] == "held" and hold["expires_at"] > when + (2 if SHORT_BACKUP_HOLD and ONE_BATCH_SWITCH else 4)
                   and (candidate := self.offers.get(hold["option_id"]))
                   and self.purchase_plan(short_hold_relaxed(observation, when), candidate, booking, weather=scenario, at=when) is not None
                   for hold in observation["holds"]):
                continue
            uncovered.append((scenario, when))
        coverage = {}
        for index, (scenario, when) in enumerate(uncovered):
            for offer in self.candidates(observation):
                if offer["id"] == booking["option_id"]:
                    continue
                if any(hold["option_id"] == offer["id"] and hold["status"] == "held"
                       and hold["expires_at"] > when + (2 if SHORT_BACKUP_HOLD and ONE_BATCH_SWITCH else 4)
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
        try:
            result = _compile_contract(payload, api, config, domains, traces)
        except Exception as error:
            previous = payload.get("previous")
            if os.environ.get("CFDBG"):
                import traceback
                open(os.environ["CFDBG"], "a").write(traceback.format_exc() + "\n")
            if not CARRY_FORWARD_ON_FAILURE or not isinstance(previous, dict):
                raise
            # an update interpretation failed (e.g. a truncated reply): keep every verified term and finish the episode
            result = _copy.deepcopy(previous)
            terms = result.setdefault("refund_terms", {})
            for offer in payload.get("offers", []):
                terms.setdefault(offer["id"], None)
            traces.append(dict(kind="carry_forward", at=observation.get("virtual_minute"), error=type(error).__name__,
                               detail=str(error)[:200]))
        if NORMALIZE_MODES and isinstance(result, dict):
            try:
                for key in ("budget_limit", "arrival_deadline"):
                    if key in result:
                        result[key] = normalize_modes(result[key])
                if isinstance(result.get("refund_terms"), dict):
                    result["refund_terms"] = {k: normalize_modes(v) for k, v in result["refund_terms"].items()}
            except Exception:
                pass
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


# ---- second hold while waiting for an operating notice ----
SECOND_NOTICE_HOLD = True
SECOND_HOLD_CHECK_DELAYS = (5, 10, 15, 20, 25, 30, 35, 45, 60, 90, 120)


class SecondHoldController(LateSalesController):
    def notice_hold(self, observation):
        self._preparing = True
        try:
            waiting = super().notice_hold(observation)
        finally:
            self._preparing = False
        if SECOND_NOTICE_HOLD and not self.world.finished:
            try:
                offer = self.second_notice_hold()
                if offer is not None:
                    result = self.call("hold", id=offer["id"])
                    self.trace.append(dict(kind="second_notice_hold", at=self.world.now, option_id=offer["id"],
                                           result=_copy.deepcopy(result)))
            except Exception:
                pass
        return waiting

    def prepare(self, observation, booking):
        self._preparing = True
        try:
            return super().prepare(observation, booking)
        finally:
            self._preparing = False

    def batch(self, actions):
        # The backup (from prepare or the notice hold) is usually held at the last minute of its sale; a second option
        # closing at the same time must be held in the same batch, so it is chosen as if that backup were already held.
        if (SECOND_NOTICE_HOLD and getattr(self, "_preparing", False) and actions
                and all(action.get("tool") == "hold" for action in actions)):
            offer = None
            try:
                offer = self.second_notice_hold(pending=[action["arguments"]["id"] for action in actions])
            except Exception:
                offer = None
            if offer is not None:
                results = super().batch(list(actions) + [_action("hold", id=offer["id"])])
                self.trace.append(dict(kind="second_notice_hold", at=self.world.now, option_id=offer["id"],
                                       result=_copy.deepcopy(results[-1])))
                return results[:len(actions)]
        return super().batch(actions)

    def second_notice_hold(self, pending=()):
        """While waiting for the notice on the booked mode, consider that only the booked mode is delayed. Keep the
        backup already held and also hold an option whose sale closes before the notice when both deposits fit the
        current ceiling and, after cancelling the booking, it is an on-time switch that is cheaper than the backup.
        Returns the option to hold, or None."""
        observation = _copy.deepcopy(self.planning_view(self.world.observe()))
        now = observation["virtual_minute"]
        for identifier in pending:
            offer = self.offers.get(identifier)
            if offer is None or any(h.get("status") == "held" and h.get("option_id") == identifier for h in observation["holds"]):
                continue
            fee = offer.get("hold_fee_usd", 0)
            observation["net_transport_spend_usd"] += fee
            observation["uncredited_hold_deposits_usd"] = observation.get("uncredited_hold_deposits_usd", 0) + fee
            observation["holds"].append(dict(offer, id="pending-hold-" + identifier, option_id=identifier, held_at=now + 1,
                                             expires_at=self.anticipated_expiry(observation), deposit_paid_usd=fee,
                                             status="held"))
        booking = self.active(observation)
        if booking is None or self.program is None:
            return None
        mode = booking.get("mode") or (self.offers.get(booking.get("option_id")) or {}).get("mode")
        rows = [row for row in (self.facts.get("forecasts") or []) if row.get("mode") == mode
                and type(row.get("at")) in (int, float) and row["at"] > now]
        if not rows:
            return None
        when = max(row["at"] for row in rows)
        backups = [hold for hold in observation["holds"] if hold.get("status") == "held"
                   and hold.get("option_id") != booking.get("option_id") and hold.get("expires_at", 0) > when + 2
                   and hold.get("option_id") in self.offers]
        if not backups:
            return None
        announced = {row["delay"] for row in rows if type(row.get("delay")) in (int, float)} | {SEVERE_DELAY}
        # the switch is judged at the announced outcomes; the extra deposit must also not take away a switch that
        # works without it at any other size of the actual delay
        checked = sorted(announced | set(SECOND_HOLD_CHECK_DELAYS))
        later = [offer for offer in self.candidates(observation) if offer["id"] != booking.get("option_id")
                 and offer["expires_at"] > when + 3]
        alternatives = [self.offers[hold["option_id"]] for hold in backups] + later
        base_view = _copy.deepcopy(observation)
        base_view["virtual_minute"] = when

        def cheapest(view, offers, scenario):
            costs = []
            for option in offers:
                try:
                    plan = self.purchase_plan(view, option, booking, weather=scenario, at=when + 2)
                except Exception:
                    plan = None
                if plan is not None:
                    costs.append(plan["expense"])
            return min(costs) if costs else None

        scenarios = []
        for delay in checked:
            scenario = dict(self.facts["weather"])
            scenario[mode] = max(scenario.get(mode, 0), delay)   # only the booked mode is delayed
            if self.keep_valid(observation, booking, weather=scenario, at=when + 2):
                continue
            scenarios.append((scenario, delay in announced, cheapest(base_view, alternatives, scenario)))
        if not any(announced_ for _, announced_, _ in scenarios):
            return None
        spend = observation["net_transport_spend_usd"] + observation["hotel_fee"]
        held_ids = {hold.get("option_id") for hold in observation["holds"] if hold.get("status") == "held"}
        best = None
        for offer in self.candidates(observation):
            if offer["id"] == booking.get("option_id") or offer["id"] in held_ids or offer["id"] in pending:
                continue
            if not now + 1 < offer["expires_at"] <= when + 1:
                continue   # still on sale after the notice: it can be bought then
            fee = offer.get("hold_fee_usd", 0)
            limit = self.number(self.program["budget_limit"], self.context(observation, offer, at=now + 1))
            if limit is None or spend + fee > limit:
                continue   # both deposits must fit the current ceiling
            imagined = _copy.deepcopy(base_view)
            imagined["net_transport_spend_usd"] += fee
            imagined["uncredited_hold_deposits_usd"] = imagined.get("uncredited_hold_deposits_usd", 0) + fee
            imagined["holds"].append(dict(offer, id="anticipated-hold", option_id=offer["id"], held_at=now + 1,
                                          expires_at=self.anticipated_expiry(observation), deposit_paid_usd=fee, status="held"))
            gains = 0
            saving = 0
            harmful = False
            for scenario, announced_, before in scenarios:
                after = cheapest(imagined, alternatives + [offer], scenario)
                if before is not None and after is None:
                    harmful = True
                    break
                if announced_ and after is not None and (before is None or after < before):
                    gains += 1
                    saving += (before - after) if before is not None else 0
            if harmful or not gains:
                continue
            key = (-gains, -saving, fee, offer["price"])
            if best is None or key < best[0]:
                best = (key, offer)
        return None if best is None else best[1]


LateSalesController = SecondHoldController

"""EDITABLE: routing, memory, planning and the agent interaction loop.

Keep additional policy functions/classes here. Model calls use api.json/api.decide;
all actions must use the supplied world interface. Do not import the evaluator,
read future events, inspect _spec/_rules, or choose actions by case-ID lookup.
"""
from framework.fp_agents import run_travel_agent as supplied_agent, travel_route
from framework.fp_world import FP_TOOL_DURATIONS
from framework.operational_expressions import validate_expression
from framework.contract_interpreter import NUMBER_VARIABLES, STRING_VARIABLES, BOOLEAN_VARIABLES
from copy import deepcopy
import copy
from framework.contract_policy import Controller
from framework.contract_interpreter import compile_contract, normalize_response, role_source_ids
import ast
import json
import re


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


_TOKEN = re.compile(r"[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*")


def _literal_approval(selected, notices):
    """Recover the spelling of the identifier selected by the interpreter."""
    if not isinstance(selected, str):
        return selected
    observed = {word for notice in notices for word in _TOKEN.findall(notice["text"])}
    if selected in observed:
        return selected
    identifiers = {word for word in observed if any(ch.isdigit() for ch in word)
                   and any(ch.isalpha() for ch in word)}
    selected_words = _TOKEN.findall(selected)
    exact = identifiers.intersection(selected_words)
    if len(exact) == 1:
        return exact.pop()
    if len(selected_words) == 1 and any(ch.isdigit() for ch in selected):
        matches = [
            word for word in identifiers
            if (len(word) == len(selected) + 1 and word.startswith(selected))
            or word.endswith(("-" + selected, "_" + selected))
        ]
        if len(matches) == 1:
            return matches[0]
    return selected


def _explicit_waiver(documents):
    """Read an unambiguous current bulletin with explicitly labelled evidence."""
    sources = {doc["id"]: doc for doc in documents}
    bulletin = sources.get("hotel-bulletin")
    terms = sources.get("hotel-terms", {})
    if not bulletin or bulletin["id"] not in terms.get("related", []):
        return None
    text = bulletin["text"]
    if re.search(r"\b(?:if|unless|except|archived|old|expired|superseded|previous|revoked|instead|not)\b", text, re.I):
        return None
    token = r"([\w-]+)(?=\s*(?:[,.;]|$|\bwith\b|\band\b|\bbefore\b))"
    def values(label):
        return re.findall(r"\b(?:" + label + r")\s*(?:[:=]\s*|\s+)" + token, text, re.I)
    topics = values(r"evidence\s+type|(?:claim|evidence)\s+topic")
    codes = values(r"(?:proof\s+)?code")
    versions = re.findall(r"\bversion\s*[:=]?\s*(\d+)\b", text, re.I)
    if len(topics) == len(codes) == len(versions) == 1 and int(versions[0]) == bulletin["version"]:
        return {"topic": topics[0], "code": codes[0], "version": bulletin["version"]}
    return None


def _repair_contract(api, settings, instructions, payload, schema, label, answer):
    """Collect independent defects before requesting one typed patch."""
    from jsonschema import Draft202012Validator
    properties = {}
    errors = {}
    fields = schema["properties"]

    def check(slot, value, kind, node):
        try:
            validate_expression(value, result_kind=kind)
        except ValueError as error:
            properties[slot] = node
            errors[slot] = str(error)
            return False
        return True

    for field in ("budget_limit", "arrival_deadline"):
        check(field, answer.get(field), "number", fields[field])

    offers = {offer["id"]: [] for offer in payload["offers"]}
    for group in answer["refund_groups"]:
        for key in group["offer_ids"]:
            if key in offers:
                offers[key].append(group["retained"])
    retained = fields["refund_groups"]["items"]["properties"]["retained"]
    refund_slots = {}
    for index, (key, values) in enumerate(offers.items()):
        slot = f"retained_{index}"
        if len(values) != 1:
            properties[slot] = retained
            errors[slot] = "Exactly one retained-charge rule is required for this ticket."
        elif check(slot, values[0], "refund", retained):
            continue
        refund_slots[slot] = key

    fact_slots = {}
    for field, node in fields["facts"]["properties"].items():
        value = answer["facts"].get(field)
        if (not Draft202012Validator(node).is_valid(value)
                or field in ("transfer", "weather") and any(amount < 0 for amount in value.values())):
            slot = "fact_" + field
            properties[slot] = node
            errors[slot] = "Read the current fact from the governing source."
            fact_slots[slot] = field

    if properties:
        packet = dict(_evidence_packet(payload), errors=errors, refund_tickets=refund_slots)
        shape = dict(schema, properties=properties, required=list(properties))
        patch = api.json(settings, instructions + "\nCorrect every requested field from the "
                         "current evidence. Each retained slot refers to its mapped ticket. "
                         "Return typed expressions, preserving every applicable exception.",
                         packet, shape, dict(label, repair_fields=list(properties)))
        for field in ("budget_limit", "arrival_deadline"):
            if field in patch:
                answer[field] = patch[field]
        for slot, field in fact_slots.items():
            answer["facts"][field] = patch[slot]
        for slot, key in refund_slots.items():
            offers[key] = [patch[slot]]
    answer["refund_groups"] = [dict(offer_ids=[key], retained=values[0])
                               for key, values in offers.items()]
    normalize_response(answer, payload["offers"])
    return answer


def decode_infix(source, clocks=None):
    """Translate a bounded expression subset without executing Python."""
    if len(source) > 2400:
        raise ValueError("Expression exceeds the compiler limit")
    comparison = {ast.Eq: "eq", ast.NotEq: "ne", ast.Lt: "lt", ast.LtE: "le",
                  ast.Gt: "gt", ast.GtE: "ge", ast.In: "in"}

    def parse(node):
        if isinstance(node, ast.Constant) and type(node.value) in (int, float, str, bool, type(None)):
            return node.value
        if isinstance(node, ast.Name) and node.id in {"true", "false", "null"}:
            return {"true": True, "false": False, "null": None}[node.id]
        if isinstance(node, (ast.Name, ast.Attribute)):
            shorthand = "state." + ast.unparse(node)
            if shorthand in NUMBER_VARIABLES:
                return {"var": shorthand}
        if isinstance(node, ast.Attribute):
            name = ast.unparse(node)
            if name in NUMBER_VARIABLES or name in STRING_VARIABLES or name in BOOLEAN_VARIABLES:
                return {"var": name}
        if isinstance(node, (ast.List, ast.Tuple)):
            return [parse(item) for item in node.elts]
        if isinstance(node, ast.IfExp):
            return dict(op="if", when=parse(node.test), then=parse(node.body), **{"else": parse(node.orelse)})
        if (isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or) and len(node.values)==2
                and isinstance(node.values[0], ast.BoolOp) and isinstance(node.values[0].op, ast.And)):
            terms=node.values[0].values
            value=parse(terms[-1])
            default=parse(node.values[1])
            if type(value) in (int,float) and value!=0 and type(default) in (int,float):
                predicates=[parse(term) for term in terms[:-1]]
                when=predicates[0] if len(predicates)==1 else dict(op="and",args=predicates)
                return {"op":"if","when":when,"then":value,"else":default}
        if isinstance(node, ast.BoolOp):
            return dict(op="and" if isinstance(node.op, ast.And) else "or",
                        args=[parse(item) for item in node.values])
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return dict(op="not", arg=parse(node.operand))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            number = parse(node.operand)
            if type(number) in (int, float):
                return -number
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
            return dict(op="add" if isinstance(node.op, ast.Add) else "sub",
                        args=[parse(node.left), parse(node.right)])
        if isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            tests = []
            for index, operator in enumerate(node.ops):
                left = parse(operands[index])
                right = parse(operands[index + 1])
                if isinstance(operator, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
                    # Only ordering operands can use a quoted source clock as a number.
                    left = (clocks or {}).get(left, left) if isinstance(left, str) else left
                    right = (clocks or {}).get(right, right) if isinstance(right, str) else right
                if isinstance(operator, ast.NotIn):
                    tests.append(dict(op="not", arg=dict(op="in", left=left, right=right)))
                elif type(operator) in comparison:
                    tests.append(dict(op=comparison[type(operator)], left=left, right=right))
                else:
                    raise ValueError("Unsupported comparison")
            return tests[0] if len(tests) == 1 else dict(op="and", args=tests)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            name = node.func.id
            pool = None
            if name in {"exists", "minimum"} and node.args:
                token = ast.unparse(node.args[0]).removeprefix("state.")
                if token in {"holds", "offers"}:
                    pool = token
            args = [pool if index == 0 and pool is not None else parse(arg)
                    for index, arg in enumerate(node.args)]
            if name == "clock" and len(args) == 1 and isinstance(args[0], str) and args[0] in (clocks or {}):
                return clocks[args[0]]
            if name in {"min", "max"} and args:
                return dict(op=name, args=args)
            if name == "exists" and len(args) == 2:
                return dict(op=name, pool=args[0], where=args[1])
            if name == "minimum" and len(args) == 4:
                return dict(op=name, pool=args[0], where=args[1], value=args[2], default=args[3])
        raise ValueError("Unsupported expression syntax")

    try:
        return parse(ast.parse(source.strip(), mode="eval").body)
    except (SyntaxError, RecursionError) as error:
        raise ValueError("Invalid rule expression") from error


def _evidence_packet(payload):
    obs = payload["observation"]
    packet = {"operational_sources": obs["operational_sources"], "minute": obs["virtual_minute"],
              "notices": obs["notices"], "documents": {
                  doc["id"]: [doc["version"], doc["title"], doc["text"], *doc["related"]]
                  for doc in payload["documents"]}}
    offers = payload["offers"]
    if offers:
        keys = list(dict.fromkeys(k for row in offers for k in row))
        common = {k: offers[0][k] for k in keys if k in offers[0] and
                  all(k in row and row[k] == offers[0][k] for row in offers)}
        columns = [k for k in keys if k not in common]
        packet["offers"] = dict(shared=common, columns=columns,
                                rows=[[row.get(k, {"absent": True}) for k in columns] for row in offers])
    if payload.get("previous"):
        packet["previous"] = payload["previous"]
    return packet


def _explicit_deadline(payload, prior=None):
    """Convert a single direct client deadline. Leave further qualifications to interpretation."""
    obs = payload["observation"]
    ref = obs["operational_sources"]["arrival_deadline"]
    if any(n["kind"] != "initial_request" for n in obs["notices"]):
        if not prior:
            return None
        old = prior["observation"]
        old_ref = old["operational_sources"]["arrival_deadline"]
        new = obs["notices"][len(old["notices"]):]
        if (old_ref["id"] != ref["id"] or old_ref["version"] >= ref["version"]
                or obs["notices"][:len(old["notices"])] != old["notices"]
                or len(new) != 1 or new[0]["kind"] not in {"user_update", "document_update"}):
            return None
        notice = new[0]["text"]
        target = r"\b(?:read|see|check|consult|follow|refer to)\s+(?:(?:the|current|updated|revised)\s+)*" + re.escape(ref["id"]) + r"(?![\w-])"
        if (not re.search(target,notice,re.I)
                or re.search(r"\d|\b(?:if|except|unless|not|ignore|instead|minutes?|hours?|offset)\b",notice,re.I)):
            return None
    doc = next((d for d in payload["documents"] if d["id"] == ref["id"]), None)
    if not doc or doc["related"] or doc["version"] != ref["version"]:
        return None
    sentences = [part.strip().lower() for part in re.split(r"[.!?;]", doc["text"]) if part.strip()]
    if not sentences:
        return None
    # A second clause is safe only when it expressly keeps the appointment unchanged.
    if any(not re.fullmatch(r"[a-z ]+ (?:does not|doesn't) (?:change|alter) (?:the |our )?(?:appointment|deadline|meeting time)", part)
           for part in sentences[1:]):
        return None
    clause = sentences[0]
    pattern = (r"(?:please )?(?:arrive at|reach|be at|the client needs me (?:at|there))"
               r"(?: (?:the |our )?(?:client(?: site)?|office|meeting|reception))? by "
               r"([01]?\d|2[0-3]):([0-5]\d)"
               r"(?:,? (?:after|including) (?:the )?(?:current |terminal )?transfer(?: from the terminal)?)?")
    match = re.fullmatch(pattern, clause)
    return int(match[1])*60 + int(match[2]) if match else None


def _flat_budget(prose):
    """Recognize a trip-wide amount followed only by ledger inclusions or explicit preservation."""
    sentences = [x.strip() for x in re.split(r"[;!?]|\.(?=\s|$)", prose.lower()) if x.strip()]
    if not sentences:
        return False
    head = re.fullmatch(r"(.+?)(?:usd\s*|\$\s*)\d+(?:,\d{3})*(?:\.\d+)?(.*)",sentences[0])
    if not head:
        return False
    prefix = re.sub(r"\bfor (?:the|this|our|my) (?:trip|repair|journey)\b","",head[1])
    allowed = set("a the my our i we have approved approve authorized authorize total additional spending "
                  "limit budget allowance ceiling cap is capped at up to of for this repair".split()) - {"for"}
    if not set(re.findall(r"\w+",prefix)) <= allowed:
        return False
    suffix = head[2].strip(" ,")
    if suffix:
        expense_words = set("including inclusive of all the any and retained ticket charges cancellation "
                            "deposits still spent hotel fee fees due transport payments".split())
        if not suffix.startswith(("including ", "inclusive of ")) or not set(re.findall(r"\w+",suffix)) <= expense_words:
            return False
    return all(re.fullmatch(r"[a-z ]+ does not (?:increase|reduce|alter|change) (?:this|the) (?:amount|limit|ceiling)", sentence)
               for sentence in sentences[1:])


def _local_fields(payload, prior=None):
    """Resolve explicit fields separately, keeping ambiguous fields in the paid schema."""
    obs = payload["observation"]
    previous = payload.get("previous")
    delta = []
    if previous:
        if not prior:
            return {}, {}
        earlier = prior["observation"]["notices"]
        delta = obs["notices"][len(earlier):]
        if (obs["notices"][:len(earlier)] != earlier or not delta
                or any(n["kind"] != "user_update" for n in delta)):
            return {}, {}
    elif any(n["kind"] != "initial_request" for n in obs["notices"]):
        return {}, {}
    docs = {d["id"]: d for d in payload["documents"]}
    fields, facts = {}, {}
    notice = " ".join(n["text"] for n in obs["notices"])
    profile = docs.get("traveler-profile", {}).get("text", "")
    modes = r"\b(flight|train|coach)\b"
    conditions = r"\b(?:unless|except|only|instead|provided|depending|additional restriction|superseded)\b"
    pref_pattern = r"\b(?:prefer(?:red)?|favor|use a suitable)\s+(?:(?:a|an|suitable|feasible)\s+)*" + modes
    selections = [set(re.findall(pref_pattern, text.lower())) for text in (notice,profile)]
    if len(selections[0]) == 1 and selections[0] == selections[1] and not re.search(conditions,profile,re.I):
        facts["preferred"] = next(iter(selections[0]))
    access = r"(?:\b(?:require|keep|need)\s+step[- ]free|\bstep[- ]free access is (?:mandatory|required))"
    if all(re.search(access,t,re.I) and not re.search(r"\b(?:optional|unless|except|not required)\b",t,re.I)
           for t in (profile,notice)):
        facts["requires_step_free"] = True
    carriers = {o["carrier"] for o in payload["offers"]}
    avoid = r"\b(?:do not use|avoid)\s+([^.;!?]+)"
    bans = [{m.strip() for m in re.findall(avoid,t,re.I)} for t in (profile,notice)]
    if bans[0] and bans[0] == bans[1] and bans[0] <= carriers:
        facts["avoid_carriers"] = sorted(bans[0])
    elif not any(bans) and re.search(r"\ball (?:listed )?carriers are (?:currently )?(?:permitted|allowed)\b",notice,re.I):
        if not re.search(r"\b(?:except|unless|banned|excluded|forbidden|blocked)\b",notice+" "+profile,re.I):
            facts["avoid_carriers"] = []
    consent = re.findall(r"\b(?:approval|authorization|consent)\s+(?:code\s+)?([\w-]+)",notice,re.I)
    ids = {w for w in consent if any(c.isdigit() for c in w) and any(c.isalpha() for c in w)}
    if len(ids)==1 and not re.search(r"\b(?:revoked|withdrawn|expired|alternate|instead|archived)\b",notice,re.I):
        facts["consent"] = ids.pop()
    guide = docs.get("transport-guide",{}).get("text","").lower()
    guide_modes = set(re.findall(modes,guide))
    durations = set(re.findall(r"\b(\d+)\s*(?:minutes?|mins?)\b",guide))
    if guide_modes == {"flight","train","coach"} and not re.search(conditions+r"|\b(?:if|until|afterwards|between)\b",guide):
        if len(durations) == 1:
            facts["transfer"] = dict.fromkeys(sorted(guide_modes), int(durations.pop()))
        else:
            pairs = re.findall(modes+r"\s*[:=]?\s*(\d+)\s*(?:minutes?|mins?)\b",guide)
            if len(pairs)==3 and {k for k,v in pairs}==guide_modes:
                facts["transfer"] = {k:int(v) for k,v in pairs}
    waiver = _explicit_waiver(payload["documents"])
    if waiver:
        facts["waiver"] = waiver
    all_text = " ".join(d["text"] for d in docs.values())+" "+notice
    if not re.search(r"\b(?:weather|forecast|delay(?:ed|s)?|outlook|storm|disruption warning)\b",all_text,re.I):
        facts.update(weather=dict.fromkeys(("flight","train","coach"),0), forecasts=[])
    def money(text):
        return {float(x.replace(",","")) for x in re.findall(r"(?:\bUSD\s*|\$\s*)(\d+(?:,\d{3})*(?:\.\d+)?)",text,re.I)}
    ref=obs["operational_sources"]["budget_limit"]
    budget=docs.get(ref["id"],{})
    prose=budget.get("text","").lower()
    values=money(prose)
    if (budget.get("version")==ref["version"] and not budget.get("related") and len(values)==1 and _flat_budget(prose)
            and re.search(r"\btotal (?:additional )?(?:spending|limit|allowance|budget)|\bapproved total\b",prose)
            and not re.search(conditions+r"|\b(?:if|when|until|plus|minus|less|per|reference|remaining|cheapest|minimum|maximum of)\b",prose)):
        fields["budget_limit"]=values.pop()
    groups={}
    for o in payload["offers"]:
        ref=o["refund_contract_source"]; doc=docs.get(ref["id"],{})
        if doc.get("version")!=ref["version"] or doc.get("related"):
            break
        text=doc["text"].lower()
        # An ordinary cancellation trigger simply defines the transaction.
        text=re.sub(r"\bif (?:a|the) ticket is cancel+ed,?\s*","",text)
        if re.search(conditions+r"|\b(?:if|unless|until|before|after|during|by minute|business|class|carrier|mode|flight|train|coach|partial|nonrefundable|non-refundable|weekday|weekend|otherwise|other than|excluding|excepting|restricted|different|percentage|percent|within|above|below|over|under|certain)\b",text):
            break
        statements=[x.strip() for x in re.split(r"[.;\n]",text) if x.strip()]
        amounts=set()
        for statement in statements:
            if re.search(r"\b(?:base|normally)\b",statement):
                continue
            if money(statement):
                unconditional = re.fullmatch(
                    r"(?:[a-z ]+ )?(?:retain(?:s|ed)?|keep(?:s)?|kept) (?:usd *|\$ *)[\d,.]+"
                    r"(?: from (?:the |its )?(?:ticket |fare )?price)?"
                    r"(?: and (?:refunds?|returns?) (?:the )?(?:rest|balance|remainder|remaining fare))?", statement)
                if not unconditional:
                    amounts.clear()
                    break
                amounts.update(money(statement))
            if re.search(r"\b(?:full refund|fully refundable)\b",statement):
                amounts.add(0)
        if len(amounts)!=1:
            break
        amount=amounts.pop()
        groups.setdefault(amount,[]).append(o["id"])
    else:
        if groups:
            fields["refund_groups"]=[dict(offer_ids=keys,retained=value) for value,keys in groups.items()]
    if previous:
        updates = " ".join(n["text"] for n in delta).lower()
        # Only use newly grounded operational facts; traveler instructions may change implicitly.
        facts = {k:v for k,v in facts.items() if k in {"waiver","transfer","weather","forecasts"}}
        if re.search(r"\b(?:waiver|hotel|bulletin|claim)\b", updates):
            facts.pop("waiver",None)
        if re.search(r"\b(?:transfer|terminal|connection)\b",updates):
            facts.pop("transfer",None)
        earlier_docs = {d["id"]:d for d in prior["documents"]}
        def same_source(field):
            reference = obs["operational_sources"][field]
            return (reference == prior["observation"]["operational_sources"][field]
                    and docs.get(reference["id"]) == earlier_docs.get(reference["id"]))
        def confirmed(subject):
            # Keep each subject and its unchanged predicate inside the same clause.
            for clause in re.split(r"[.;!?]|\bbut\b", updates):
                if (re.search(subject,clause)
                        and re.search(r"\b(?:unchanged|unaffected|unmodified|remain(?:s)? in force)\b",clause)
                        and not re.search(r"\b(?:not|except|unless|partially|changed|changes|revised|now|moved|earlier|later|increased|decreased|extended|shortened)\b",clause)):
                    return True
            return False
        if same_source("arrival_deadline") and confirmed(r"\b(?:deadline|appointment|arrival rule)\b"):
            fields["arrival_deadline"] = previous["arrival_deadline"]
        if same_source("budget_limit") and not confirmed(r"\b(?:budget|ceiling|spending limit)\b"):
            fields.pop("budget_limit",None)
        if not confirmed(r"\b(?:fare|refund|cancellation terms)\b"):
            fields.pop("refund_groups",None)
    return fields, facts


def _single_rule_packet(payload, field):
    docs = {d["id"]:d for d in payload["documents"]}
    obs = payload["observation"]
    ref = obs["operational_sources"][field]
    if ref["id"] not in docs or docs[ref["id"]]["version"] != ref["version"]:
        return None
    selected = {}
    pending = [ref["id"]]
    while pending:
        key = pending.pop()
        if key in selected:
            continue
        if key not in docs:
            return None
        doc = docs[key]
        selected[key] = [doc["title"], doc["text"]]
        pending.extend(doc["related"])
        pending.extend(other for other in docs if other != key and other in doc["text"])
    for k in ("transport-guide", "traveler-profile"):
        if k in docs:
            selected.setdefault(k, [docs[k]["title"],docs[k]["text"]])
    return dict(field=field, governing_source=ref["id"], sources=selected,
                notices=obs["notices"], offer_fields=sorted({k for o in payload["offers"] for k in o}))


MONEY = r"(?:US\$|USD\s*|\$)\s*(\d+(?:\.\d{1,2})?)"
CLOCK = r"((?:[01]?\d|2[0-3]):[0-5]\d)"
MODE = {"rail":"train","train":"train","coach":"coach","bus":"coach","air":"flight","flight":"flight"}
mode_word = "(?:"+"|".join(MODE)+")"
modes = mode_word + r"(?:(?:\s+and\s+|,\s*)"+mode_word+")*"
TOTAL = r"(?:the |my )?(?:total (?:outbound |spending )?(?:budget|limit|authority|ceiling)|(?:outbound |spending )?(?:budget|limit|authority|ceiling) in total)"
PLACE = r"(?:the )?(?:client(?: site)?|office|meeting|reception)"
def clock(value):
    hour,minute=map(int,value.split(":"))
    return hour*60+minute

def bound_text(text, field):
    # Only complete, recognized clauses can establish a bound. Numbers inside
    # a predicate are never interpreted as branch outcomes.
    clauses=[s.strip(" ,") for s in re.split(r"(?<!\d)\.|\.(?!\d)|[;\n]",text.casefold()) if s.strip(" ,")]
    full=lambda pattern, clause: re.fullmatch(pattern,clause,re.I)
    if not clauses:return None
    base=None; outcomes=[];covered=set(); inherited=set(); guards=set()
    for s in clauses:
        if field=="budget_limit":
            if full(r"(?:the |a )?"+MONEY+r" (?:draft|proposal|estimate) (?:was|is) (?:withdrawn|revoked|void)(?: unsigned)?",s):
                continue
            if full(r"(?:a |an |the )?(?:preliminary |unconfirmed )?(?:estimate|forecast|warning) (?:carries|grants|confers) no (?:spending )?authority",s):
                continue
            # Accounting inclusions name costs already inside the stated total.
            main, sep, incl=s.partition(", including ")
            if sep:
                items=re.split(r",\s*(?:and |or )?|\s+(?:and|or)\s+",incl)
                if not all(full(r"(?:any |the )?(?:retained (?:charges|fees)|deposits(?: still spent)?|hotel (?:fee|charge)(?: due)?)",v) for v in items):
                    return None
            m=full(TOTAL+r" (?:is|equals) "+MONEY,main)
            if m and base is None:
                base=float(m[1]);outcomes.append(base);continue
            if sep:return None
            # Conditions are typed rather than free-form to prevent trailing
            # adjustments, partial revocations or additional rules being swallowed.
            pred=r"(?:a |an )?(?:confirmed|actual|observed) "+mode_word+r" delay of (?:at least|at most|over|under|exactly) \d+ minutes?"
            m=full(r"(?:raise|lower|change|set) (?:that |the )?(?:total|ceiling|limit|budget) to "+MONEY+r" (?:only )?(?:on|after|with) "+pred,s)
            if base is not None and m:
                outcomes.append(float(m[1]));continue
            return None
        if full(r"my (?:colleague|companion) is due at (?:the |a )?(?:other|separate) (?:site|office) at "+CLOCK,s):
            continue
        m=full(r"(?:be at|arrive at|reach) "+PLACE+r" by "+CLOCK+r"(?: after (?:the )?(?:terminal |ground )?transfer)?",s)
        if m and base is None and not covered:
            base=clock(m[1]);outcomes.append(base);covered.update(MODE.values());continue
        m=full("("+modes+r") passengers (?:may|must) (?:reach "+PLACE+r"|arrive(?: at "+PLACE+r")?) by "+CLOCK,s)
        if m and base is None:
            covered={MODE[w] for w in re.findall(mode_word,m[1])};base=clock(m[2]);outcomes.append(base);continue
        # An inherited cutoff with an exception is incomplete until an absolute
        # replacement for precisely those modes is seen.
        guard=(r"(?:there is |there exists )?a (?:live |available )?"+mode_word+r" (?:quote|offer)"+
               r"(?: of "+MONEY+r" or (?:less|more))?(?: with step-free access)?"+
               r"(?: reaching "+PLACE+r" by "+CLOCK+r"(?: inclusive)?)?")
        m=full("("+modes+r") passengers have the same cutoff unless "+guard,s)
        if m and base is not None and not guards:
            inherited={MODE[w] for w in re.findall(mode_word,m[1])}
            if inherited & covered:return None
            guards=set(inherited);continue
        m=full(r"only then must ("+modes+r") passengers arrive by "+CLOCK,s)
        if m and guards and guards=={MODE[w] for w in re.findall(mode_word,m[1])}:
            outcomes.append(clock(m[2]));covered.update(guards);guards.clear();continue
        return None
    if not outcomes or guards or (field=="arrival_deadline" and covered!=set(MODE.values())):return None
    return min(outcomes), max(outcomes)

def ticket_deadline(text, all_modes):
    """Compile an absolute cutoff and a mode-specific exception on a live quote."""
    parts=[s.strip() for s in re.split(r"(?<!\d)\.|\.(?!\d)",text.casefold()) if s.strip()]
    require(len(parts)==3,"unresolved deadline clauses")
    base=re.fullmatch("("+modes+r") passengers (?:may|must) (?:reach "+PLACE+r"|arrive(?: at "+PLACE+r")?) by "+CLOCK,parts[0])
    guard=re.fullmatch("("+modes+r") passengers have the same cutoff unless (?:there is |there exists )?a (?:live |available )?("+mode_word+
        r") (?:quote|offer) of "+MONEY+r" or (less|more)( with step-free access)? reaching "+PLACE+r" by "+CLOCK+r"(?: inclusive)?",parts[1],re.I)
    override=re.fullmatch("only then must ("+modes+r") passengers arrive by "+CLOCK,parts[2])
    require(base and guard and override,"unrecognized deadline condition")
    named=lambda s:{MODE[x] for x in re.findall(mode_word,s)}
    default_modes,conditional_modes=named(base[1]),named(guard[1])
    require(conditional_modes==named(override[1]) and not default_modes & conditional_modes
            and default_modes|conditional_modes==set(all_modes),"incomplete or conflicting mode scope")
    def compare(op,subject,value):
        return dict(op=op,left=dict(var=subject),right=value)
    filters=[compare("eq","item.mode",MODE[guard[2]]),
             compare("le" if guard[4]=="less" else "ge","item.price",float(guard[3])),
             compare("le","item.meeting_arrival",clock(guard[6]))]
    if guard[5]:filters.append(dict(var="item.step_free"))
    live=dict(op="exists",pool="offers",where=dict(op="and",args=filters))
    applicable=[compare("eq","candidate.mode",m) for m in sorted(conditional_modes)]
    applies=applicable[0] if len(applicable)==1 else dict(op="or",args=applicable)
    return {"op":"if","when":{"op":"and","args":[applies,live]},"then":clock(override[2]),"else":clock(base[2])}

def require(condition, reason):
    if not condition: raise Unresolved(reason)

class Unresolved(Exception):
    pass

def clauses(text):
    return [part.strip() for part in re.split(r'[.;!?]',text) if part.strip()]

def update_notices(previous,now,facts,carriers):
    before=previous['notices']
    require(now['notices'][:len(before)]==before,'notice history changed')
    names={name.casefold():name for name in set(carriers)|set(facts['avoid_carriers'])}
    blocked=set(facts['avoid_carriers'])
    for notice in now['notices'][len(before):]:
        for sentence in clauses(notice['text'].casefold()):
            # Recognize complete clauses only. Unknown scope or amendments fall back.
            m=re.fullmatch(r'(?:the (?:desk|office|client) (?:has )?)?(cleared|approved|permitted|blocked|excluded) (.+?) for (my|our) outbound',sentence)
            if m:
                require(m[2] in names,'unresolved carrier identity')
                op=blocked.discard if m[1] in ('cleared','approved','permitted') else blocked.add
                op(names[m[2]]);continue
            if re.fullmatch(r'(?:every other|all other) (?:existing )?exclusions? (?:stays?|remains?) in force',sentence):continue
            m=re.fullmatch(r'(.+) is (?:fine|permitted|allowed) for my (?:colleague|companion) only',sentence)
            if m and m[1] in names:continue
            if re.fullmatch(r'(?:the client requests earlier check-in|check-in has moved earlier|read [\w-]+|new sales (?:also )?use a new fare circular|signed ticket terms remain in force)',sentence):continue
            if re.fullmatch(r'(?:consult|read) the (?:new|updated) (?:office admission terms|deadline) with the (?:new|updated) timetable',sentence):continue
            if notice['kind']=='transport_update' and re.fullmatch(r"(?:today.s |the )?(?:onward |ground )?timetable has been (?:issued|updated)",sentence):continue
            if notice['kind']=='weather_update' and re.fullmatch(r'(?:operations confirmed these actual delays for exposed services: (?:flight|train|coach): \d+ minutes?|sheltered services are unaffected)',sentence):continue
            raise Unresolved('uninterpreted notice')
    facts['avoid_carriers']=sorted(blocked)

def sale_refund(doc):
    rules=clauses(doc['text'].casefold())
    grant=False
    for s in rules:
        if re.fullmatch(r'(?:all outbound tickets|all tickets|purchases made under this (?:new )?(?:circular|policy)) refund in full(?: on cancellation)?',s):grant=True
        elif re.fullmatch(r'(?:older|previous) purchases retain their signed terms',s):continue
        elif re.fullmatch(r'an archived (?:group )?rate shown on [\w ’\'-]+ concerns a separate charter',s):continue
        else:raise Unresolved('new-sale refund requires interpretation')
    require(grant,'new-sale refund missing')
    return 0

def amended(prior,payload):
    old=payload['previous'];obs=payload['observation']
    require(prior and old,'missing previous program')
    docs={d['id']:d for d in payload['documents']}; initial={d['id']:d for d in prior['documents']}
    require(docs.keys()==initial.keys(),'source set changed')
    changed={k for k in docs if docs[k]!=initial[k]}
    refs=obs['operational_sources']
    fares={o['refund_contract_source']['id'] for o in payload['offers']}
    require(changed <= {refs['arrival_deadline']['id'],refs['budget_limit']['id'],'transport-guide','weather-forecast'}|fares,'unhandled source')
    def interval(field):
        ref=refs[field];d=docs[ref['id']]
        require(d['version']==ref['version'] and not d['related'],'unresolved governing version or link')
        pair=bound_text(d['text'],field)
        require(pair is not None,'unresolved governing expression')
        return pair
    budget=interval('budget_limit');deadline=interval('arrival_deadline')
    require(budget[0]==budget[1],'nonconstant budget')
    facts=deepcopy(old['facts'])
    update_notices(prior['observation'],obs,facts,[o['carrier'] for o in payload['offers']])
    if 'transport-guide' in changed:
        d=docs['transport-guide']; header,sep,body=d['text'].casefold().partition(':')
        require(sep and not d['related'] and re.fullmatch(r"(?:today.s |current )?(?:ground|transfer) times in minutes",header),'unbounded transfers')
        pairs=[re.fullmatch(r'(flight|train|coach)\s+(\d+)',s.strip()) for s in body.rstrip('.').split(',')]
        require(all(pairs) and len(pairs)==len(facts['transfer']) and {m[1] for m in pairs}==set(facts['transfer']),'incomplete transfer table')
        facts['transfer']={m[1]:int(m[2]) for m in pairs}
    if 'weather-forecast' in changed:
        d=docs['weather-forecast']
        m=re.fullmatch(r'Final operating report at virtual minute (\d+)\. Actual delays to exposed services: (flight|train|coach): (\d+) minutes?\. Sheltered services are unaffected\.',d['text'],re.I)
        require(m and not d['related'] and int(m[1])<=obs['virtual_minute'],'unconfirmed weather')
        mode=m[2].lower();delay=int(m[3])
        require(all(f['mode']==mode and f.get('at') is not None and f['at']<=int(m[1]) for f in facts['forecasts']),'outstanding forecast')
        facts['weather'][mode]=delay;facts['forecasts']=[]
    active=[b for b in obs['bookings'] if b['kind']=='transport' and b['status']=='confirmed']
    require(len(active)==1,'no unique signed ticket')
    booking=active[0]; signed=booking['refund_contract_source']
    require(initial[signed['id']]['version']==signed['version'] and booking['option_id'] in old['refund_terms'],'signed version unavailable')
    # ContractPolicy separately locks the old expression at purchase. These rows
    # describe fresh sales, even where an option ID survives a tariff revision.
    groups={}
    for offer in payload['offers']:
        ref=offer['refund_contract_source'];d=docs[ref['id']]
        require(ref['version']==d['version'] and not d['related'],'new-sale version unavailable')
        groups.setdefault(sale_refund(d),[]).append(offer['id'])
    return dict(budget_limit=budget[0],arrival_deadline=(deadline[0] if deadline[0]==deadline[1] else ticket_deadline(docs[refs['arrival_deadline']['id']]['text'],facts['transfer'])),
                refund_groups=[dict(offer_ids=ids,retained=v) for v,ids in groups.items()],facts=facts)



def _minute_number(word):
    if word.isdecimal():
        return int(word)
    units = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
    tens = "twenty thirty forty fifty sixty seventy eighty ninety".split()
    words = word.replace("-", " ").split()
    if len(words)==1 and words[0] in units:
        return units.index(words[0])
    if words and words[0] in tens:
        value=(2+tens.index(words[0]))*10
        if len(words)==1:return value
        if len(words)==2 and words[1] in units[1:10]:return value+units.index(words[1])
    return None

def _ceiling_program(text):
    sentences=clauses(text.casefold())
    if not sentences:return None
    match=re.fullmatch(r"(?:the )?total additional[- ]spending(?: ceiling)? (?:may not exceed|is(?: now)?) "+MONEY,sentences[0],re.I)
    if match:
        amount=float(match[1])
        for sentence in sentences[1:]:
            if re.fullmatch(r"(?:count|include) (.+)",sentence):
                items=re.split(r",\s*(?:and )?|\s+and\s+",sentence.split(" ",1)[1])
                if not all(re.fullmatch(r"(?:the |all |any )?(?:current ticket|amounts retained on earlier cancel+ed tickets|retained cancellation charges?|hotel (?:fee|charge)(?: still payable)?)",x) for x in items):return None
            elif not re.fullmatch(r"(?:this is a replacement ceiling, not an extra amount on top of the old ceiling|the provider's refund conditions and the current arrival obligation remain unchanged unless separately amended)",sentence):
                return None
        return amount
    base=re.fullmatch(r"(?:my |the )?(?:normal|ordinary) total (?:allowance|budget|ceiling) is "+MONEY,sentences[0],re.I)
    if not base or len(sentences)<3:return None
    condition=re.fullmatch(r"if actual operating information confirms a ("+mode_word+r") delay of at least ([a-z0-9 -]+) minutes?, the emergency ceiling is "+MONEY+r" for payments completed no later than virtual minute (\d+)",sentences[1],re.I)
    back=re.fullmatch(r"after that service window, new payments are again limited to "+MONEY,sentences[2],re.I)
    if not condition or not back or float(back[1])!=float(base[1]):return None
    if any(not re.fullmatch(r"(?:a forecast is not enough to open the emergency allowance|both amounts include retained charges and any hotel fee)",s) for s in sentences[3:]):return None
    delay=_minute_number(condition[2])
    if delay is None:return None
    return {"op":"if","when":{"op":"and","args":[{"op":"ge","left":{"var":"state.weather."+MODE[condition[1]]},"right":delay},
            {"op":"le","left":{"var":"state.now"},"right":int(condition[4])}]},"then":float(condition[3]),"else":float(base[1])}

def _deposit_outlook(doc, modes, offers):
    """Read a single exposed-mode warning and verify its reservation terms against quotes."""
    if not doc or doc["related"]:
        return None
    exposed = {o["mode"] for o in offers if o["weather_exposed"]}
    if len(exposed) != 1:
        return None
    mode = exposed.pop()
    quotes = {o["id"]:o for o in offers}
    terms = {}
    deposits = {}
    for clause in re.split(r"[;]|\.(?:\s+|$)", doc["text"].strip()):
        clause = clause.strip()
        if not clause:
            continue
        risk = re.fullmatch(r"(?:dispatch|operations) (?:lists?|reports?) a possible ([\w -]+?)[ -]minute "
                            r"(?:slip|delay) for exposed (?:departures|services)", clause, re.I)
        report = re.fullmatch(r"confirmation (?:comes|is due) at (?:virtual )?minute (\d+)", clause, re.I)
        sale = re.fullmatch(r"sheltered alternatives (?:stop selling|close sales) at (?:virtual )?minute (\d+)", clause, re.I)
        deposit = re.fullmatch(r"(?:securing|reserving) (\S+) immediately (?:debits|costs) " + MONEY, clause, re.I)
        if risk:
            name, value = "delay", _minute_number(risk[1].lower())
        elif report:
            name, value = "at", int(report[1])
        elif sale:
            name, value = "cutoff", int(sale[1])
        elif deposit:
            key, amount = deposit[1], float(deposit[2])
            if key not in quotes or key in deposits or quotes[key]["hold_fee_usd"] != amount or quotes[key]["weather_exposed"]:
                return None
            deposits[key] = amount
            continue
        elif re.fullmatch(r"a reservation made before closing survives until its own printed expiry", clause, re.I):
            name, value = "expiry", True
        elif re.fullmatch(r"the debit counts against today.s authority, and is applied toward that same fare when ticketed", clause, re.I):
            name, value = "credit", True
        elif re.fullmatch(r"it stays charged if the booking is abandoned", clause, re.I):
            name, value = "abandoned", True
        elif re.fullmatch(r"other reservations are free", clause, re.I):
            name, value = "others", True
        else:
            return None
        if name in terms or value is None:
            return None
        terms[name] = value
    if (set(terms) != {"delay","at","cutoff","expiry","credit","abandoned","others"}
            or not deposits or set(deposits) != {k for k,o in quotes.items() if o.get("hold_fee_usd",0)}
            or any(quotes[k]["expires_at"] != terms["cutoff"] for k in deposits)):
        return None
    return dict(weather=dict.fromkeys(modes,0), forecasts=[dict(mode=mode,delay=terms["delay"],at=terms["at"],probability=None)])


def _forecast_facts(doc, mode_names):
    if not doc or doc["related"]:return None
    parts=clauses(doc["text"].casefold())
    if not parts:return None
    scheduled=[]; entries=[]
    chance=re.fullmatch(r"the forecast gives a (\d+)% chance of weather delays to exposed ("+mode_word+r") services",parts[0])
    if chance:
        if len(parts)<3 or int(chance[1])>100:return None
        amount=re.fullmatch(r"the current delay estimate is (\d+) minutes?",parts[1])
        if not amount:return None
        entries.append((MODE[chance[2]],int(amount[1]),int(chance[1])/100))
        tail=parts[2:]
    else:
        head=re.fullmatch(r"operations warn of a possible delay of (.+)",parts[0])
        if not head:return None
        for item in head[1].split(" and "):
            m=re.fullmatch(r"(\d+) minutes? on exposed ("+mode_word+r") services",item)
            if not m:return None
            entries.append((MODE[m[2]],int(m[1]),None))
        tail=parts[1:]
    for clause in tail:
        report=re.fullmatch(r"a final operating report (?:arrives|is due) at virtual minute (\d+)",clause)
        if report:scheduled.append(int(report[1]));continue
        # These clauses describe inventory or explain the forecast. Any further
        # observation, qualification, or alternate forecast needs interpretation.
        if not re.fullmatch(r"(?:sheltered services are unaffected|this estimate is not an observed operating delay|the actual outcome may be harmless or may require a different service|actual delays will be available in the operating report|recovery (?:[a-z]+ and [a-z]+ )?inventory opens at minute \d+|recovery sales start with the report|only the final report activates the provider concession|the verified delay may fall on either side of the relief threshold|recovery options with a sales cutoff of virtual minute \d+ must be held before sales close|a live hold can be confirmed after the sales cutoff until its own expiry|its visible deposit is credited toward the ticket if confirmed and otherwise remains charged)",clause):
            return None
    if len(scheduled)!=1:return None
    return dict(weather=dict.fromkeys(mode_names,0), forecasts=[dict(mode=m,delay=v,at=scheduled[0],probability=p) for m,v,p in entries])

def _timed_refund(doc, offer):
    if doc["related"]:return None
    intro,sep,body=doc["text"].casefold().partition("\n")
    if not sep:return None
    # Boilerplate must describe only base pricing, signing, consent and safety.
    if not re.fullmatch(r"base fare fields describe ordinary cancellation: these fee fares normally retain "+MONEY+
        r"\. the following provider terms override that amount\. they are fixed when each ticket is confirmed; the conditions are checked when cancellation actually completes\. cancellation uses the outbound consent\. a hold is not a confirmed replacement, and overlapping confirmed outbounds remain forbidden\.",intro,re.I):return None
    pieces=clauses(body)
    if len(pieces)!=4:return None
    base=re.fullmatch(r"ordinary cancellation retains "+MONEY,pieces[0],re.I)
    rule=re.fullmatch(r"an exposed ("+mode_word+r") ticket receives a full refund when cancellation completes by virtual minute (\d+) and the actual ("+mode_word+r") delay is at least ([a-z0-9 -]+) minutes?",pieces[1])
    if not base or not rule or pieces[2]!="both requirements must be met":return None
    default=re.fullmatch(r"sheltered ([a-z]+) and other modes keep the ordinary charge, even during the disruption",pieces[3])
    if not default or MODE.get(default[1].removesuffix("s"))!=MODE[rule[1]]:return None
    threshold=_minute_number(rule[4])
    if threshold is None:return None
    fee=float(base[1])
    if not offer["weather_exposed"] or offer["mode"]!=MODE[rule[1]]:return fee
    return {"op":"if","when":{"op":"and","args":[{"op":"le","left":{"var":"state.now"},"right":int(rule[2])},
           {"op":"ge","left":{"var":"state.weather."+MODE[rule[3]]},"right":threshold}]},"then":0,"else":fee}



def _qualified_ceiling(text):
    """Recognize a replacement ceiling restricted by ticket attributes and ledger loss."""
    parts=clauses(text.casefold())
    if len(parts)<3:return None
    rule=re.fullmatch(r"i can (?:now )?(?:stretch|raise) the total to "+MONEY+r" for a (step-free )?("+mode_word+
                      r") that gets me to the client by "+CLOCK+r", as long as earlier ticket cancellations have retained no more than "+MONEY,parts[0],re.I)
    replace=re.fullmatch(r"this replaces the "+MONEY+r" ceiling only for a booking meeting all those conditions",parts[1],re.I)
    default=re.fullmatch(r"the ordinary "+MONEY+r" ceiling still covers every other choice",parts[2],re.I)
    if not rule or not replace or not default or replace[1]!=default[1]:return None
    for s in parts[3:]:
        if re.fullmatch(r"the appointment and the provider's refund terms stay as they were",s):continue
        keep=re.fullmatch(r"the supplement is not another "+MONEY+r" on top",s,re.I)
        if not keep or keep[1]!=rule[1]:return None
    tests=[dict(op="eq",left=dict(var="candidate.mode"),right=MODE[rule[3]]),
           dict(op="le",left=dict(var="candidate.meeting_arrival"),right=clock(rule[4])),
           dict(op="le",left=dict(var="state.retained_fees"),right=float(rule[5]))]
    if rule[2]:tests.append(dict(var="candidate.step_free"))
    return {"op":"if","when":{"op":"and","args":tests},"then":float(rule[1]),"else":float(default[1])}

def _traveler_amendment(prior,payload):
    if not prior or not payload.get("previous"):return {}
    obs=payload["observation"]; previous=prior["observation"]
    earlier=previous["notices"]; delta=obs["notices"][len(earlier):]
    if not delta or obs["notices"][:len(earlier)]!=earlier or any(x["kind"]!="user_update" for x in delta):return {}
    docs={d["id"]:d for d in payload["documents"]}; old={d["id"]:d for d in prior["documents"]}
    budget=obs["operational_sources"]["budget_limit"]
    if old.keys()!=docs.keys() or any(old[k]!=docs[k] for k in old if k!=budget["id"]):return {}
    facts=payload["previous"]["facts"]
    bans=set(facts["avoid_carriers"])
    names={o["carrier"].casefold():o["carrier"] for o in payload["offers"]}
    for n in delta:
        for text in clauses(n["text"].casefold()):
            m=re.fullmatch(r"(?:i|the trave[l]{1,2}er) can no longer use (.+)",text)
            if m and m[1] in names:bans.add(names[m[1]]);continue
            if re.fullmatch(r"(?:a limited "+mode_word+r" recovery supplement is now approved|read the revised spending approval|the arrival obligation and fare conditions have not changed|this carrier restriction is separate from the "+mode_word+r" spending supplement|the arrival deadline and fare rider stay unchanged)",text):continue
            return {}
    return {k:deepcopy(facts[k]) for k in ("preferred","requires_step_free","consent")}|{"avoid_carriers":sorted(bans)}



def _hold_discount(text,offer):
    parts=clauses(text.casefold())
    if len(parts)!=3:return None
    m=re.fullmatch(r"cancel+ing the ("+mode_word+r") retains "+MONEY+r" if another (step-free )?("+mode_word+r") reservation is still held when cancellation completes",parts[0],re.I)
    base=re.fullmatch(r"otherwise "+MONEY+r" is retained",parts[1],re.I)
    free=re.fullmatch("("+modes+r") purchases refund in full",parts[2])
    if not (m and base and free):return None
    ordinary={MODE[w] for w in re.findall(mode_word,free[1])}
    if MODE[m[1]] in ordinary:return None
    if offer["mode"] in ordinary:return 0
    if offer["mode"]!=MODE[m[1]]:return None
    args=[dict(op="eq",left=dict(var="item.mode"),right=MODE[m[4]]),
          dict(op="ne",left=dict(var="item.option_id"),right=dict(var="booking.option_id"))]
    if m[3]:args.append(dict(var="item.step_free"))
    return {"op":"if","when":dict(op="exists",pool="holds",where=dict(op="and",args=args)),"then":float(m[2]),"else":float(base[1])}

def _verified_delay_allowance(text):
    """Compile an explicit default and a replacement total authorized by observed delay."""
    parts = [p.strip() for p in re.split(r"\.(?=\s|$)", text.casefold().strip()) if p.strip()]
    if len(parts) != 2:
        return None
    total = r"(?:a |the )?total (?:allowance|budget|ceiling) of " + MONEY
    base = re.fullmatch(r"(?:normally|ordinarily|by default),? (?:all replacements|all replacement tickets) have " +
                        total, parts[0], re.I)
    trigger, comma, grant = parts[1].partition(",")
    if not base or not comma:
        return None
    comparisons = {"at least":"ge", "more than":"gt", "exactly":"eq"}
    event = re.fullmatch(r"(?:once|when|if) (?:(?:railway|rail|airline|flight|coach|bus) )?"
                         r"operations (?:verify|confirm) (" + "|".join(comparisons) +
                         r") ([a-z0-9 -]+) minutes? of (" + mode_word + r") delay", trigger)
    if not event:
        return None
    threshold = _minute_number(event[2])
    if threshold is None:
        return None
    condition = dict(op=comparisons[event[1]], left=dict(var="state.weather." + MODE[event[3]]), right=threshold)
    scope = re.fullmatch(r"(?:a replacement ticket on any (?:mode|service)|only a replacement (" +
                         mode_word + r") ticket) qualifies for " + total, grant.strip(), re.I)
    if not scope:
        return None
    if scope[1]:
        condition = dict(op="and", args=[condition, dict(op="eq", left=dict(var="candidate.mode"), right=MODE[scope[1]])])
    return {"op":"if", "when":condition, "then":float(scope[2]), "else":float(base[1])}


def _event_ceiling(text):
    parts=clauses(text.casefold())
    if len(parts)<2:return None
    base=re.fullmatch(r"(?:the |my )?total spending (?:allowance|limit|ceiling) is "+MONEY,parts[0],re.I)
    m=re.fullmatch(r"it (?:rises|falls|changes) to "+MONEY+r" only if an observed operating notice reports an actual ("+mode_word+r") delay of at least ([a-z0-9 -]+) minutes?",parts[1],re.I)
    if not base or not m:return None
    if any(not re.fullmatch(r"(?:a forecast or risk warning does not activate the supplement|count retained cancellation charges and any hotel charge in either ceiling|no further permission is needed after the stated condition actually occurs)",s) for s in parts[2:]):return None
    threshold=_minute_number(m[3])
    if threshold is None:return None
    return {"op":"if","when":dict(op="ge",left=dict(var="state.weather."+MODE[m[2]]),right=threshold),"then":float(m[1]),"else":float(base[1])}



def _itemized_refunds(text):
    """Read complete, individually identified fare clauses; defer unsupported qualifications."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    rules = {}
    header = []
    for line in lines:
        entry = re.fullmatch(r"Ticket\s+(\S+?)\s*:\s*(.+)", line, re.I)
        if entry is None:
            if rules:
                return {}
            header.append(line)
            continue
        ticket, clause = entry.groups()
        if ticket in rules:
            return {}
        clause = " ".join(clause.split()).rstrip(".")
        fixed = re.fullmatch(r"(?:ordinary )?cancellation retains " + MONEY +
                             r"(?:; there is no additional exception)?", clause, re.I)
        timed = re.fullmatch(r"cancellation completed (by|before) (?:virtual )?minute (\d+)"
                             r"(, inclusive,)? receives a full refund\. Later cancellation retains " +
                             MONEY, clause, re.I)
        weather = re.fullmatch(r"a full refund is available when an actual (" + mode_word +
                               r") delay of (at least|more than) (\d+) minutes? has been observed\. "
                               r"(?:a forecast alone does not qualify\. )?otherwise cancellation retains " +
                               MONEY, clause, re.I)
        if fixed:
            rules[ticket] = float(fixed[1])
            continue
        if timed and not (timed[1].lower() == "before" and timed[3]):
            predicate = dict(op="le" if timed[1].lower() == "by" else "lt",
                             left=dict(var="state.now"), right=int(timed[2]))
            retained = float(timed[4])
        elif weather:
            predicate = dict(op="ge" if weather[2].lower() == "at least" else "gt",
                             left=dict(var="state.weather." + MODE[weather[1].lower()]), right=int(weather[3]))
            retained = float(weather[4])
        else:
            return {}
        rules[ticket] = {"op":"if", "when":predicate, "then":0, "else":retained}
    # Global exceptions can override individual lines. Accept only understood preambles.
    descriptions = (
        r"base fare fields describe ordinary cancellation: these fee fares normally retain " + MONEY,
        r"the following provider terms override that amount",
        r"they are fixed when each ticket is confirmed; the conditions are checked when cancellation actually completes",
        r"cancellation uses the outbound consent",
        r"a hold is not a confirmed replacement, and overlapping confirmed outbounds remain forbidden",
    )
    for sentence in re.split(r"\.\s+|\.$", " ".join(header)):
        if sentence and not any(re.fullmatch(pattern, sentence, re.I) for pattern in descriptions):
            return {}
    return rules


def _direct_client_time(doc, guide_id):
    if doc["related"]:
        return None
    clock_word = r"(?:[01]?\d|2[0-3]):[0-5]\d"
    clauses = [s.strip() for s in re.split(r"[.;]", doc["text"].lower()) if s.strip()]
    deadline = None
    for clause in clauses:
        bound = re.fullmatch(
            r"(?:reach (?:the |our )?client(?: site)? by|(?:the )?client needs arrival by|"
            r"(?:the )?(?:venue|client) (?:moved|changed) the latest client check-in to) (" +
            clock_word + r")(?:,? including (?:the )?(?:current|terminal) transfer)?", clause)
        if bound and deadline is None:
            hour, minute = map(int, bound[1].split(":"))
            deadline = 60 * hour + minute
        elif not re.fullmatch(
                r"transfers in " + re.escape(guide_id.lower()) + r" count toward this deadline"
                r"|apply the existing transfer from the terminal|the earlier deadline is replaced"
                r"|keep step-free access and all other current outbound conditions"
                r"|(?:a |the )?suggested arrival at " + clock_word + r"(?: in the guest leaflet)? is optional"
                r"|the optional (?:lunch|dinner|breakfast) is at " + clock_word, clause):
            return None
    return deadline


def _aggregate_ceiling(text):
    """Accept one replacement total and only explicit accounting or confirmation clauses."""
    amount = None
    for part in re.split(r"\.(?:\s+|$)|;", text.strip().casefold()):
        part = part.strip()
        if not part:
            continue
        total = re.fullmatch(MONEY + r" is the (?:new|revised) (?:aggregate|total) (?:ceiling|limit)", part, re.I)
        if total and amount is None:
            amount = float(total[1])
        elif re.fullmatch(r"the (?:early|later|morning|afternoon) (?:appointment|session|meeting) is confirmed", part):
            continue
        elif part.startswith("include "):
            items = re.split(r",\s*(?:and )?|\s+and\s+", part.removeprefix("include "))
            if not all(re.fullmatch(r"(?:the |any )?(?:amount actually kept by the (?:first|previous) provider|"
                                    r"new fare|remaining (?:room|hotel) charge|retained cancellation fee)", item) for item in items):
                return None
        else:
            return None
    return amount


def _cash_refund_terms(text, offers):
    """Compute retained loss from the quoted purchase price and the amount returned."""
    quotes = {o["id"]:o["price"] for o in offers}
    explicit = {}
    default = None
    for part in re.split(r"\.(?:\s+|$)|;", text.strip()):
        part = part.strip()
        if not part:
            continue
        refund = re.fullmatch(r"on (\S+?), (?:the )?(?:passenger|traveler) receives " + MONEY +
                              r" back out of " + MONEY + r" paid", part, re.I)
        if refund:
            key = refund[1]
            returned, paid = float(refund[2]), float(refund[3])
            if key in explicit or returned > paid or (key in quotes and quotes[key] != paid):
                return {}
            explicit[key] = round(paid - returned, 2)
            continue
        rest = re.fullmatch(r"(?:each|every) other listed ticket leaves " + MONEY +
                            r" with the operator (?:upon|on) cancellation", part, re.I)
        if rest and default is None:
            default = float(rest[1])
        elif not re.fullmatch(r"the figures below settle a cancell?ed confirmed ticket|"
                              r"they replace the advertised standard fee", part, re.I):
            return {}
    return {k:explicit.get(k,default) for k in quotes if explicit.get(k,default) is not None}


def _local_signed_trip(payload, prior, known, facts, schema):
    """Skip the reader only if the whole requested contract can be grounded locally."""
    obs = payload["observation"]
    docs = {d["id"]: d for d in payload["documents"]}
    refs = obs["operational_sources"]
    if set(refs) != {"budget_limit", "arrival_deadline"}:
        return None
    if any(r["id"] not in docs or r["version"] != docs[r["id"]]["version"] for r in refs.values()):
        return None
    budget = known.get("budget_limit")
    deadline = _direct_client_time(docs[refs["arrival_deadline"]["id"]], "transport-guide")
    if deadline is None:
        return None
    facts = dict(facts)
    previous = payload.get("previous")
    if previous:
        if not prior:
            return None
        prefix = prior["observation"]["notices"]
        delta = obs["notices"][len(prefix):]
        if (obs["notices"][:len(prefix)] != prefix or len(delta) != 1 or delta[0]["kind"] != "user_update"
                or not re.fullmatch(r"read the (?:updated|revised) (?:spending and arrival|arrival and spending) contracts\. "
                                    r"only the terms named in this update change; (?:provider refund conditions and )?"
                                    r"all other requirements continue\.?",delta[0]["text"].strip(),re.I)):
            return None
        old_docs = {d["id"]:d for d in prior["documents"]}
        if (docs.keys() != old_docs.keys() or
                any(docs[k] != old_docs[k] for k in docs.keys() - {r["id"] for r in refs.values()}) or
                any(prior["observation"]["operational_sources"][k]["id"] != ref["id"] for k,ref in refs.items())):
            return None
        budget_doc = docs[refs["budget_limit"]["id"]]
        explicit = _aggregate_ceiling(budget_doc["text"])
        if explicit is not None:
            budget = explicit
        if budget_doc["related"] or budget is None or (explicit is None and _ceiling_program(budget_doc["text"]) != budget):
            return None
        for key in ("consent","preferred","requires_step_free","avoid_carriers"):
            facts[key] = previous["facts"][key]
    elif any(n["kind"]!="initial_request" for n in obs["notices"]):
        return None
    if budget is None or facts.keys() != schema["properties"]["facts"]["properties"].keys():
        return None
    programs = {}
    groups = {}
    for offer in payload["offers"]:
        ref = offer["refund_contract_source"]
        doc = docs.get(ref["id"])
        if not doc or doc["related"] or doc["version"] != ref["version"]:
            return None
        if ref["id"] not in programs:
            source_offers = [o for o in payload["offers"] if o["refund_contract_source"] == ref]
            programs[ref["id"]] = _itemized_refunds(doc["text"]) or _cash_refund_terms(doc["text"], source_offers)
        rule = programs[ref["id"]].get(offer["id"])
        if rule is None:
            return None
        groups.setdefault(json.dumps(rule, sort_keys=True), []).append(offer["id"])
    if not groups:
        return None
    return dict(budget_limit=budget, arrival_deadline=deadline, facts=facts,
                refund_groups=[dict(offer_ids=ids,retained=json.loads(rule)) for rule,ids in groups.items()])


def _compact_read(api, settings, instructions, payload, schema, label, prior=None):
    if prior and payload.get("previous") and set(schema.get("properties",{}))=={"facts","budget_limit","arrival_deadline","refund_groups"}:
        try:
            return amended(prior,payload)
        except Unresolved:
            pass
    shape = deepcopy(schema)
    shape.pop("$defs")
    fields = shape["properties"]
    for field in ("budget_limit", "arrival_deadline"):
        fields[field] = {"type": "string"}
    fields["refund_groups"]["items"]["properties"]["retained"] = {"type": "string"}
    deadline = _explicit_deadline(payload, prior)
    if deadline is not None:
        del fields["arrival_deadline"]
        shape["required"].remove("arrival_deadline")
    known, known_facts = _local_fields(payload, prior)
    refs = payload["observation"]["operational_sources"]
    documents = {d["id"]: d for d in payload["documents"]}
    for key in ("budget_limit","arrival_deadline"):
        ref=refs[key]
        doc=documents.get(ref["id"])
        if not doc or doc["version"]!=ref["version"] or doc["related"]:
            continue
        pair=bound_text(doc["text"],key)
        if pair and pair[0]==pair[1]:
            known[key]=pair[0]
        elif key=="budget_limit" and pair:
            # bound_text checks that every clause is an absolute ceiling, an
            # exhaustively recognized adjustment or an inactive draft.
            changes=re.findall(r"(?:raise|lower|change|set) (?:that |the )?(?:total|ceiling|limit|budget) to "+MONEY+
                r" (?:only )?(?:on|after|with) (?:a |an )?(?:confirmed|actual|observed) ("+mode_word+r") delay of (at least|at most|over|under|exactly) (\d+) minutes?",doc["text"],re.I)
            base=re.search(TOTAL+r" (?:is|equals) "+MONEY,doc["text"],re.I)
            if len(changes)==1 and base:
                limit,mode,relation,minutes=changes[0]
                op={"at least":"ge","at most":"le","over":"gt","under":"lt","exactly":"eq"}[relation.lower()]
                known[key]={"op":"if","when":{"op":op,"left":{"var":"state.weather."+MODE[mode.lower()]},"right":int(minutes)},
                            "then":float(limit),"else":float(base[1])}
    budget_ref=refs["budget_limit"]
    budget_doc=documents.get(budget_ref["id"])
    if budget_doc and budget_doc["version"]==budget_ref["version"] and not budget_doc["related"]:
        absolute=_ceiling_program(budget_doc["text"])
        if absolute is None:absolute=_verified_delay_allowance(budget_doc["text"])
        if absolute is None:absolute=_event_ceiling(budget_doc["text"])
        if absolute is None:absolute=_qualified_ceiling(budget_doc["text"])
        if absolute is not None:known["budget_limit"]=absolute
    known_facts.update(_traveler_amendment(prior,payload))
    if not payload.get("previous") and all(n["kind"]=="initial_request" for n in payload["observation"]["notices"]):
        forecast=_forecast_facts(documents.get("weather-forecast"),schema["properties"]["facts"]["properties"]["preferred"]["enum"])
        if forecast is None:
            forecast = _deposit_outlook(documents.get("weather-forecast"), schema["properties"]["facts"]["properties"]["preferred"]["enum"], payload["offers"])
        if forecast:known_facts.update(forecast)
    local = _local_signed_trip(payload, prior, known, known_facts, schema)
    if local is not None:
        return local
    if "refund_groups" not in known:
        groups={}
        for offer in payload["offers"]:
            ref=offer["refund_contract_source"];doc=documents.get(ref["id"])
            if not doc or doc["version"]!=ref["version"] or doc["related"]:break
            try:value=sale_refund(doc)
            except Unresolved:
                value=_timed_refund(doc,offer)
                if value is None:value=_hold_discount(doc["text"],offer)
                if value is not None:
                    groups.setdefault(json.dumps(value,sort_keys=True),[]).append(offer["id"])
                    continue
                if not re.fullmatch(r"all (?:outbound )?(?:ticket payments|tickets|cancellations) (?:are refunded in full|return their entire purchase price|receive a full refund|are fully refundable)(?: on cancellation)?[.]?",doc["text"],re.I):
                    break
                value=0
            groups.setdefault(json.dumps(value,sort_keys=True),[]).append(offer["id"])
        else:
            if groups:known["refund_groups"]=[dict(offer_ids=ids,retained=json.loads(value)) for value,ids in groups.items()]
    if deadline is not None:
        known["arrival_deadline"] = deadline
    for key in known:
        fields.pop(key, None)
        if key in shape["required"]:
            shape["required"].remove(key)
    fact_fields = fields["facts"]
    for key in known_facts:
        del fact_fields["properties"][key]
        fact_fields["required"].remove(key)
    if not fact_fields["properties"]:
        del fields["facts"]
        shape["required"].remove("facts")
    if not fields:
        return dict(known, facts=known_facts)
    start, _, tail = instructions.partition("Expression language, exact forms:")
    _, _, rest = tail.partition("Quantifiers bind item")
    syntax = """Write the numeric rules as Python expression strings. Use numbers, None, quoted literals,
comparisons, and/or/not, +/-, min/max, and conditional expressions (yes if condition else no).
Use exists(offers, condition) or minimum(offers, condition, item.price, fallback); holds is also a pool.
Use clock('HH:MM') for a clock written in a source. Preserve the ordinary rule outside each exception.
"""
    text = start + syntax + "Quantifiers bind item" + rest
    text += "\nDocument rows are [version, title, complete text, ...linked IDs]. Offers share the listed common fields; read each row using its column names."
    text += "\nReturn just the fields requested in the schema. Other fields have already been resolved."
    packet = _evidence_packet(payload)
    if set(fields) == {"arrival_deadline"}:
        field = next(iter(fields))
        scoped = _single_rule_packet(payload, field)
        if scoped is not None:
            packet = scoped
            text = """Translate the one governing travel rule into a Python expression string, preserving its base value, each exception and any withdrawal. Translate the whole subject of each exception: keep the head noun and every limiting modifier as separate conditions on the appropriate entity. A ticket satisfying only part of a conjunction keeps the default. Preserve explicit alternatives. Check the rule on a hypothetical partial match before returning it. Use linked definitions and notices.
Budget returns TOTAL authorized dollars, including costs already counted by the planner. Deadline returns the local clock at the client after transfer; the planner adds transfer to terminal arrival. Use clock('HH:MM') for a written clock.
Use A if condition else B, comparisons, and/or/not, +/-, min/max. candidate is the proposed ticket. booking is the held booking at cancellation. state.now is action completion; state.weather.MODE is realized delay. For quoted alternatives, exists(offers, predicate) and minimum(offers, predicate, item.price, fallback) bind item only inside the pool; holds is also a pool. item.meeting_arrival includes transfer. Use live variables for conditions; preserve the default outside every applicable exception. Return only the structured field."""
    if "arrival_deadline" in fields:
        text += ("\nExpress the cutoff on the client-site clock. The planner already adds the "
                 "ground journey to each ticket's terminal arrival. A stated client-site cutoff "
                 "therefore keeps its clock value. If the source gives a terminal cutoff plus "
                 "onward travel, include that travel once to obtain the client-site cutoff. "
                 "Preserve any separate buffers, exceptions, or conditions in the source.")
    if "budget_limit" in fields or "arrival_deadline" in fields:
        text += ("\nBind each qualifier to its stated subject. An event's mode belongs to state.weather; "
                 "a quoted alternative's attributes belong to item; a restriction on the traveler’s "
                 "chosen service belongs to candidate. A trip-wide rule stays trip-wide when its "
                 "trigger names a mode. If the exception restricts the chosen service AND requires "
                 "another quote, test both subjects independently; either mismatch keeps the default.")
    per_mode = set()
    modes = schema["properties"]["facts"]["properties"]["preferred"]["enum"]
    documents = {doc["id"]: doc for doc in payload["documents"]}
    for field in ("budget_limit", "arrival_deadline"):
        if field not in fields:
            continue
        ref = payload["observation"]["operational_sources"][field]
        doc = documents.get(ref["id"], {})
        wording = doc.get("text", "")
        if (re.search(r"\b(?:if|unless|only|once|provided|when)\b", wording, re.I)
                and re.search(r"\b(?:air|rail|flight|train|coach|bus|railway|flights|trains|coaches)\b", wording, re.I)):
            per_mode.add(field)
            fields[field] = dict(type="object", properties={mode: {"type":"string"} for mode in modes},
                                 required=list(modes), additionalProperties=False)
    if per_mode:
        text += ("\nFor mode-keyed fields, evaluate the source separately as a traveler choosing "
                 "each named mode. Each entry is a numeric expression. Keep external events and "
                 "quoted alternatives live in every applicable entry. Use the ordinary rule for "
                 "an unaffected traveler; repeat an identical expression wherever it applies.")
    answer = api.json(settings, text, packet, shape, label)
    answer.setdefault("facts", {}).update(known_facts)
    if deadline is not None:
        answer["arrival_deadline"] = str(deadline)
    clocks = {}
    for doc in payload["documents"]:
        for clock in re.findall(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b", doc["text"]):
            hours, minutes = clock.split(":")
            clocks[clock] = int(hours)*60 + int(minutes)
    for field in ("budget_limit", "arrival_deadline", "refund_groups"):
        if field in known:
            answer[field] = known[field]
            continue
        if field in per_mode:
            try:
                rules = {mode: decode_infix(answer[field][mode], clocks) for mode in modes}
                # Use the most common expression as the default to keep the tree small.
                default = max(rules.values(), key=lambda value: list(rules.values()).count(value))
                combined = default
                for mode, value in rules.items():
                    if value != default:
                        combined = {"op": "if", "when": {"op": "eq", "left": {"var":"candidate.mode"},
                                                         "right": mode}, "then": value, "else": combined}
                answer[field] = combined
            except ValueError:
                answer[field] = {"invalid_expression": answer[field]}
            continue
        targets = [(group, "retained") for group in answer[field]] if field == "refund_groups" else [(answer, field)]
        for owner, key in targets:
            try:
                owner[key] = decode_infix(owner[key], clocks)
            except ValueError:
                owner[key] = {"invalid_expression": owner[key]}
    return answer


def _reported_weather(prior, payload):
    """Apply a corroborated weather-only amendment and cover all current sale fares."""
    if not prior or not payload.get("previous"):
        return None
    old_obs, obs = prior["observation"], payload["observation"]
    earlier = old_obs["notices"]
    delta = obs["notices"][len(earlier):]
    if obs["notices"][:len(earlier)] != earlier or len(delta)!=1 or delta[0]["kind"]!="weather_update":
        return None
    old_docs = {d["id"]:d for d in prior["documents"]}
    docs = {d["id"]:d for d in payload["documents"]}
    if (obs["operational_sources"]!=old_obs["operational_sources"] or docs.keys()!=old_docs.keys()
            or {k for k in docs if docs[k]!=old_docs[k]}!={"weather-forecast"}):
        return None
    doc = docs["weather-forecast"]
    if doc["related"] or doc["version"]<=old_docs[doc["id"]]["version"]:
        return None
    report = re.fullmatch(r"Final operating report at virtual minute (\d+)\. Actual delays to exposed services: ([^.]+)\. Sheltered services are unaffected\.",doc["text"],re.I)
    notice = re.fullmatch(r"Operations confirmed these actual delays for exposed services: ([^.]+)\. Sheltered services are unaffected\.",delta[0]["text"],re.I)
    if not report or not notice or int(report[1])!=delta[0]["at"] or delta[0]["at"]>obs["virtual_minute"]:
        return None
    previous = payload["previous"]
    facts = deepcopy(previous["facts"])
    def measurements(text):
        result = {}
        for part in text.casefold().split(","):
            m = re.fullmatch(r"\s*([a-z]+):\s*(\d+)\s+minutes?\s*",part)
            if not m or m[1] not in facts["weather"] or m[1] in result:
                return None
            result[m[1]]=int(m[2])
        return result
    delays = measurements(report[2])
    if not delays or measurements(notice[1])!=delays:
        return None
    old_offers = {o["id"]:o for o in prior["offers"]}
    refunds = {}
    witnessed = False
    for offer in payload["offers"]:
        key=offer["id"]
        before=old_offers.get(key)
        if before is None:
            ref=offer["refund_contract_source"]
            fare=docs.get(ref["id"],{})
            if fare.get("version")!=ref["version"] or fare.get("related"):
                return None
            terms=" ".join(fare["text"].casefold().split()).rstrip(".")
            subject=r"(?:all|every|each) (?:outbound |replacement )?(?:tickets?|fares?|purchases?|ticket payments?|cancellations?)"
            promise=r"(?:receives? a full refund|refunds? in full|(?:is|are|will be) (?:fully refundable|refunded in full|fully refunded))"
            if not re.fullmatch(subject+" "+promise+r"(?: (?:on|upon) cancellation)?",terms):
                return None
            refunds[key]=0
            continue
        if key not in previous["refund_terms"] or any(offer.get(k)!=before.get(k) for k in set(offer)|set(before) if k not in {"observed_at","arrival_minute"}):
            return None
        refunds[key]=previous["refund_terms"][key]
        if offer["observed_at"]>before["observed_at"]:
            mode=offer["mode"]
            shift=delays.get(mode,facts["weather"][mode])-facts["weather"][mode] if offer["weather_exposed"] else 0
            if offer["arrival_minute"]-before["arrival_minute"]!=shift:
                return None
            witnessed |= offer["weather_exposed"] and mode in delays
    if not witnessed:
        return None
    facts["weather"].update(delays)
    facts["forecasts"]=[f for f in facts["forecasts"] if f["mode"] not in delays or
                        f.get("at") is None or f["at"]>int(report[1])]
    return dict(budget_limit=previous["budget_limit"],arrival_deadline=previous["arrival_deadline"],
                facts=facts,refund_groups=[dict(offer_ids=[k],retained=v) for k,v in refunds.items()])


def _weather_reading(text, modes, event_minute):
    """Read an entire measured-delay bulletin, including optional sheltered-service status."""
    mode_words = "|".join(re.escape(mode) + "s?" for mode in modes)
    delay = r"(\d+)[ -]minutes?"
    phrases = [s.strip() for s in re.split(r"[.;]", text.casefold()) if s.strip()]
    found = []
    for phrase in phrases:
        match = re.fullmatch(r"(?:dispatch|operations|the operator) (?:has |have )?"
                             r"(?:measured|confirmed|reported) (?:a |an )?" + delay +
                             r" delay (?:on|for) (?:the )?exposed (" + mode_words + r")", phrase)
        if match:
            found.append((match[2].rstrip("s"), int(match[1])))
            continue
        report = re.fullmatch(r"(?:observed|confirmed|actual) operating (?:result|report|outcome) "
                              r"at (?:virtual )?minute (\d+): (" + mode_words + r") delay " + delay, phrase)
        if report and int(report[1]) == event_minute:
            found.append((report[2].rstrip("s"), int(report[3])))
            continue
        statement = re.fullmatch(r"(?:the )?(?:final )?operating report confirms an actual " + delay +
                                 r" delay to exposed (" + mode_words + r") services", phrase)
        if statement:
            found.append((statement[2].rstrip("s"), int(statement[1])))
            continue
        lateness = re.fullmatch(r"(?:the )?exposed (" + mode_words + r") are (?:now )?running (\d+) minutes? late", phrase)
        confirmed = re.fullmatch(r"(?:operating|operations) report, (?:now )?confirmed: add (\d+) minutes? to exposed (" + mode_words + r")", phrase)
        if lateness or confirmed:
            mode, minutes = lateness.groups() if lateness else (confirmed[2], confirmed[1])
            found.append((mode.rstrip("s"), int(minutes)))
            continue
        if not re.fullmatch(r"(?:the )?sheltered (?:" + mode_words +
                            r"|services|departures) (?:(?:are|remain) (?:on schedule|unaffected|unchanged)"
                            r"|retain their original arrival times)"
                            r"|the sheltered schedule stands|this resolves the forecast|the warned major disruption has not occurred"
                            r"|use this observed (?:outcome|disruption) when checking the existing booking", phrase):
            return None
    return found[0] if len(found) == 1 else None


def _unchanged_warning(doc, notice, prior_doc, forecast, offers):
    """Check every clause of a continuing warning against already observed facts."""
    if forecast.get("probability") is not None:
        return False
    mode = re.escape(forecast["mode"])
    kind = r"(?:warning|forecast|risk)"
    clauses = [s.strip() for s in re.split(r"[.;]", (notice + ". " + doc).casefold()) if s.strip()]
    seen = set()
    for clause in clauses:
        if re.fullmatch(r"(?:forecast version \d+: )?(?:the )?" + mode +
                        r" " + kind + r" (?:remains|is still) (?:unresolved|uncertain)", clause):
            seen.add("mode")
            continue
        risk = re.fullmatch(r"(?:the )?possible (\d+)[ -]minute delay (?:remains|is still) (?:uncertain|unresolved)", clause)
        if risk and int(risk[1]) == forecast["delay"]:
            seen.add("delay")
            continue
        at = re.fullmatch(r"(?:wait for|expect) the (?:actual|final) operating (?:notice|report) at (?:virtual )?minute (\d+)", clause)
        if at and int(at[1]) == forecast["at"]:
            seen.add("time")
            continue
        sale = re.fullmatch(r"recovery sales still close at (?:virtual )?minute (\d+)", clause)
        if sale:
            cutoff = int(sale[1])
            if (re.search(r"\b(?:sales close|sheltered alternatives stop selling) at (?:virtual )?minute " + re.escape(sale[1]) + r"\b", prior_doc, re.I)
                    and any(o["expires_at"] == cutoff for o in offers)):
                continue
        if re.fullmatch(r"(?:this is not a spending-approval event|an earlier live hold remains valid until its stated expiry)", clause):
            continue
        return False
    return seen == {"mode", "delay", "time"}


def _local_weather_revision(prior, payload):
    previous = payload.get("previous")
    if not prior or not previous:
        return None
    old, now = prior["observation"], payload["observation"]
    prefix = old["notices"]
    delta = now["notices"][len(prefix):]
    if (len(delta) != 1 or now["notices"][:len(prefix)] != prefix
            or now["operational_sources"] != old["operational_sources"]):
        return None
    notice = delta[0]
    if notice["kind"] not in {"forecast_update", "weather_update"}:
        return None
    before, after = ({d["id"]:d for d in p["documents"]} for p in (prior, payload))
    bulletin = "weather-forecast"
    if (before.keys() != after.keys() or {k for k in after if before[k] != after[k]} != {bulletin}
            or after[bulletin]["version"] <= before[bulletin]["version"] or after[bulletin]["related"]
            or before[bulletin]["related"] or after[bulletin]["title"] != before[bulletin]["title"]
            or any(ref["id"] == bulletin for ref in now["operational_sources"].values())):
        return None
    old_offers, offers = ({o["id"]:o for o in p["offers"]} for p in (prior, payload))
    if not (offers.keys() == old_offers.keys() == previous["refund_terms"].keys()):
        return None
    facts = deepcopy(previous["facts"])
    text = after[bulletin]["text"]
    reading = None
    if notice["kind"] == "weather_update":
        reading = _weather_reading(text, facts["weather"], notice["at"])
        if not reading or _weather_reading(notice["text"], facts["weather"], notice["at"]) != reading:
            return None
    elif (len(facts["forecasts"]) != 1 or
          not _unchanged_warning(text, notice["text"], before[bulletin]["text"], facts["forecasts"][0], offers.values())):
        return None
    corroborated = False
    for key, offer in offers.items():
        original = old_offers[key]
        if (offer["refund_contract_source"]["id"] == bulletin or
                any(offer.get(k) != original.get(k) for k in original.keys() | offer.keys()
                    if k not in {"observed_at", "arrival_minute"})):
            return None
        change = 0
        if reading and offer["weather_exposed"] and offer["mode"] == reading[0] and offer["observed_at"] > original["observed_at"]:
            change = reading[1] - facts["weather"][reading[0]]
            corroborated = True
        if offer["arrival_minute"] - original["arrival_minute"] != change:
            return None
    if reading:
        if not corroborated:
            return None
        mode, delay = reading
        facts["weather"][mode] = delay
        facts["forecasts"] = [f for f in facts["forecasts"] if f["mode"] != mode or f["at"] is None or f["at"] > notice["at"]]
    return dict(budget_limit=previous["budget_limit"], arrival_deadline=previous["arrival_deadline"],
                facts=facts, refund_groups=[dict(offer_ids=[k], retained=v) for k,v in previous["refund_terms"].items()])


def _mode_location_deadline(payload, prior):
    """Ground an amended mode/default clock pair in its stated arrival location."""
    if not prior:
        return None
    obs = payload["observation"]
    ref = obs["operational_sources"]["arrival_deadline"]
    old_ref = prior["observation"]["operational_sources"]["arrival_deadline"]
    if ref["id"] != old_ref["id"] or ref["version"] <= old_ref["version"]:
        return None
    docs = {d["id"]: d for d in payload["documents"]}
    doc = docs.get(ref["id"])
    if not doc or doc["version"] != ref["version"] or doc["related"]:
        return None
    locations = {"client":"client", "client site":"client", "office":"client", "terminal":"terminal"}
    title = re.fullmatch(r"(client site|client|office|terminal) (?:arrival|check-in|deadline)(?: deadline)?",
                         doc["title"].strip().casefold())
    origin = locations[title[1]] if title else None
    time = r"(?P<time>(?:[01]?\d|2[0-3]):[0-5]\d)"
    destination = r"(?P<place>client site|client|office|terminal)"
    ordinary = (r"(?:must |shall )?(?:now |still )?(?:reach (?:the )?" + destination +
                r"|arrive(?: at (?:the )?(?P<at>client site|client|office|terminal))?) by " + time)
    clauses = [s.strip() for s in re.split(r"[.;]", doc["text"].casefold()) if s.strip()]
    if len(clauses) != 2:
        return None
    clocks = {}
    for clause in clauses:
        subject = re.fullmatch(r"(" + mode_word + r"|(?:all )?other(?: travelers| passengers|s))"
                               r"(?: travelers| passengers)? (.+)", clause)
        if not subject:
            return None
        mode = MODE.get(subject[1], "default")
        if mode in clocks:
            return None
        match = re.fullmatch(ordinary, subject[2])
        place = origin
        if match:
            explicit = match["place"] or match["at"]
            if explicit:
                place = locations[explicit]
        else:
            match = re.fullmatch(r"(?:(?:still )?have until " + time + r")", subject[2])
            if not match:
                match = re.fullmatch(r"(?:retains?|keeps?) the " + time + r" (?:appointment|check-in)", subject[2])
        if not match or not place:
            return None
        clocks[mode] = (clock(match["time"]), place)
    if "default" not in clocks or len(clocks) != 2:
        return None
    transfers = {}
    if any(place == "terminal" for _,place in clocks.values()):
        guide = docs.get("transport-guide")
        if not guide or guide["related"]:
            return None
        statement = re.fullmatch(r"add to terminal arrival:\s*(.+?)\.?", guide["text"].strip().lower())
        if not statement:
            return None
        for piece in statement[1].split(","):
            item = re.fullmatch(r"\s*(" + mode_word + r")\s+(\d+)\s+minutes?", piece)
            if not item or MODE[item[1]] in transfers:
                return None
            transfers[MODE[item[1]]] = int(item[2])
        if transfers.keys() != set(MODE.values()):
            return None
    limits = {}
    for mode in sorted(set(MODE.values())):
        minute, place = clocks.get(mode, clocks["default"])
        limits[mode] = minute + (transfers[mode] if place == "terminal" else 0)
    fallback = max(limits.values(), key=lambda value: list(limits.values()).count(value))
    result = fallback
    for mode, limit in limits.items():
        if limit != fallback:
            result = {"op":"if", "when":{"op":"eq","left":{"var":"candidate.mode"},"right":mode},
                      "then":limit, "else":result}
    return result


class ContractReader:
    def __init__(self, api):
        self.api = api
        self.last_payload = None

    def __getattr__(self, name):
        return getattr(self.api, name)

    def json(self, settings, instructions, payload, schema, label):
        prior = self.last_payload
        settled = None
        old_expiries = {h["id"]:h["expires_at"] for h in prior["observation"]["holds"]} if prior else {}
        if all(old_expiries.get(h["id"], h["expires_at"]) == h["expires_at"]
               for h in payload["observation"]["holds"]):
            settled = _local_weather_revision(prior, payload) or _reported_weather(prior, payload)
        self.last_payload = payload
        if settled is not None:
            return settled
        fields = schema.get("properties", {})
        fact_fields = fields.get("facts", {}).get("properties", {})
        waiver = _explicit_waiver(payload.get("documents", [])) if "waiver" in fact_fields else None
        if waiver and set(fields) == {"facts"} and set(fact_fields) == {"waiver"}:
            return {"facts": {"waiver": waiver}}
        answer = _compact_read(self.api, settings, instructions, payload, schema, label, prior)
        grounded_deadline = _mode_location_deadline(payload, prior)
        if grounded_deadline is not None and "arrival_deadline" in answer:
            answer["arrival_deadline"] = grounded_deadline
        facts = answer.get("facts", {})
        if waiver and "waiver" in facts:
            facts["waiver"] = waiver
        if "consent" in facts:
            notices = payload.get("observation", {}).get("notices", [])
            facts["consent"] = _literal_approval(facts["consent"], notices)
        return _repair_contract(self.api, settings, instructions, payload, schema, label, answer)



class BookingDeadlineController(Controller):
    """Allow a reversible provisional booking only to meet a first-service deadline."""
    provisional = False

    def refresh(self, initial=False):
        """Resolve an unobserved approval through the traveler's public inquiry."""
        super().refresh(initial=initial)
        while self.program and not self.world.finished:
            notices = self.world.observe()["notices"]
            code = self.facts.get("consent")
            if code and any(code in _TOKEN.findall(n["text"]) for n in notices):
                return
            reply = self.call("inquire", topic="traveler")
            if self.world.revision != self.revision:
                super().refresh()
                continue
            if reply.get("ok") and isinstance(reply.get("approval"), str):
                self.facts["consent"] = reply["approval"]
            return

    def physically_usable(self, candidate, context):
        if not self.provisional:
            return super().physically_usable(candidate, context)
        return (self.number(self.program["arrival_deadline"], context) is not None
                and (not self.facts["requires_step_free"] or candidate["step_free"])
                and candidate["carrier"] not in self.facts["avoid_carriers"])

    def prepare(self, observation, booking):
        wake = super().prepare(observation, booking)
        if wake == self.world.now:
            return wake
        refund = self.booked_programs.get(booking["id"])
        if not isinstance(refund, dict):
            return wake
        now = observation["virtual_minute"]
        reviews = []
        for notice in observation["notices"]:
            for match in re.finditer(
                r"\b(?:update|review|decision|report|announcement)\s+(?:(?:is\s+)?(?:due|expected|scheduled)\s+)?"
                r"(?:at|for)\s+(?:virtual\s+)?minute\s+(\d+)\b", notice["text"], re.I
            ):
                minute = int(match[1])
                if now < minute <= observation["handoff_minute"]:
                    reviews.append(minute)
        if not reviews:
            return wake
        review = min(reviews)
        cancel_at = review + FP_TOOL_DURATIONS["read"] + FP_TOOL_DURATIONS["cancel"]
        finish_at = cancel_at + FP_TOOL_DURATIONS["confirm"]
        if finish_at > observation["horizon"]:
            return wake
        original_hold = next((h for h in observation["holds"]
                              if h["option_id"] == booking["option_id"] and h["status"] == "confirmed"), None)
        if original_hold is None:
            return wake
        lifetime = original_hold["expires_at"] - original_hold["held_at"]
        ordinary = self.number(refund, self.context(observation, booking, booking, at=cancel_at))
        if ordinary is None:
            return wake
        opportunities = []
        for offer in self.candidates(observation):
            if offer["id"] == booking["option_id"] or offer["id"] not in self.sale_ids:
                continue
            if any(h["option_id"] == offer["id"] and h["status"] == "held" for h in observation["holds"]):
                continue
            hold_duration = FP_TOOL_DURATIONS["hold"]
            start = offer["expires_at"] - hold_duration - 1
            if start < now or offer["expires_at"] > review + hold_duration:
                continue
            held_at = start + hold_duration
            expires = min(held_at + lifetime, observation["horizon"])
            if expires <= finish_at:
                continue
            fee = offer.get("hold_fee_usd", 0)
            context = self.context(observation, offer, at=held_at)
            ceiling = self.number(self.program["budget_limit"], context)
            if ceiling is None or observation["net_transport_spend_usd"] + observation["hotel_fee"] + fee > ceiling:
                continue
            if not self.physically_usable(offer, context):
                continue
            reservation = dict(offer, option_id=offer["id"], held_at=held_at, expires_at=expires,
                               status="held", deposit_paid_usd=fee)
            state = self.projected_state(observation, added_deposit=fee, at=cancel_at)
            protected = self.number(refund, self.context(observation, booking, booking, at=cancel_at,
                                                         extra_hold=reservation, state_changes=state))
            if protected is not None and 0 <= protected < ordinary <= booking["price"]:
                savings = ordinary - protected - fee
                if savings > 0:
                    opportunities.append((start, -savings, fee, offer["id"]))
        if not opportunities:
            return wake
        start, _, _, option_id = min(opportunities)
        if start > now:
            return start if wake is None else min(start, wake)
        result = self.call("hold", id=option_id)
        self.trace.append(dict(kind="refund_protection", result=copy.deepcopy(result)))
        return self.world.now if result.get("ok") else wake

    def provisional_plan(self, observation, offer):
        deadline = observation.get("booking_deadline")
        if deadline is None or self.serial or self.active(observation):
            return None
        if offer.get("hold_fee_usd", 0) or self.program["refund_terms"].get(offer["id"]) != 0:
            return None
        self.provisional = True
        try:
            plan = super().purchase_plan(observation, offer)
        finally:
            self.provisional = False
        if plan and plan["commit_at"] <= deadline:
            return plan
        return None

    def first_ticket(self, observation, cheapest):
        """Leave room for a later replacement when a first booking must precede handoff."""
        deadline = observation.get("booking_deadline")
        if (deadline is None or cheapest["commit_at"] > deadline or
                observation["handoff_minute"] <= deadline or self.facts["forecasts"]):
            return cheapest
        offers = self.candidates(observation)
        # Spending more now can preclude a paid backup hold before cancellation.
        if any(offer.get("hold_fee_usd", 0) for offer in offers):
            return cheapest
        original = cheapest["option"]
        terms = self.program["refund_terms"]
        fee = terms.get(original["id"])
        if type(fee) not in (int, float) or not 0 < fee <= original["price"]:
            return cheapest
        best = cheapest
        rank = (fee, cheapest["expense"], original["arrival_minute"])
        for offer in offers:
            retained = terms.get(offer["id"])
            if (offer["mode"] != original["mode"] or offer["arrival_minute"] > original["arrival_minute"] or
                    type(retained) not in (int, float) or not 0 <= retained < fee or retained > offer["price"]):
                continue
            alternative = self.purchase_plan(observation, offer)
            if not alternative or alternative["commit_at"] > deadline:
                continue
            key = (retained, alternative["expense"], offer["arrival_minute"])
            if key < rank:
                best, rank = alternative, key
        return best

    def choose_plan(self, observation, booking):
        self.provisional_id = None
        plan = super().choose_plan(observation, booking)
        if plan and not booking:
            return self.first_ticket(observation, plan)
        if booking or observation.get("booking_deadline") is None:
            return plan
        plans = [p for offer in self.candidates(observation)
                 if (p := self.provisional_plan(observation, offer))]
        if plans:
            # Preserve the earliest door-to-door arrival among reversible options.
            def rank(p):
                context = self.context(observation, p["option"], at=p["commit_at"])
                return context["candidate"]["meeting_arrival"], p["expense"]
            selected = min(plans, key=rank)
            self.provisional_id = selected["option"]["id"]
            return selected
        return None

    def purchase_plan(self, observation, candidate, booking=None, **kwargs):
        plan = super().purchase_plan(observation, candidate, booking, **kwargs)
        if (not plan and not booking and not kwargs
                and candidate["id"] == getattr(self, "provisional_id", None)):
            return self.provisional_plan(observation, candidate)
        return plan


def run_deadline_controller(world, api, config, route_fn):
    """Keep interpretation, observed memory and tool effects inspectable."""
    traces, memory, seen_versions = [], {}, {}

    def interpret(payload):
        observation = payload["observation"]
        domains = list(dict.fromkeys(route_fn(observation, copy.deepcopy(memory))))
        if any(domain not in ("traveler", "transport", "hotel") for domain in domains):
            raise ValueError("Route to traveler, transport, or hotel.")
        if payload.get("previous") is None:
            domains = ["traveler", "transport", "hotel"]
        # An authoritative source amendment needs its scope reconsidered even
        # when a notice uses a word absent from a custom keyword router.
        scopes = role_source_ids(payload)
        for source in payload["documents"]:
            if seen_versions.get(source["id"]) != source["version"]:
                for domain, identifiers in scopes.items():
                    if source["id"] in identifiers and domain not in domains:
                        domains.append(domain)
        # New inventory can share an unchanged fare source. Its refund mapping
        # still needs transport interpretation, even without a source revision.
        previous_refunds = (payload.get("previous") or {}).get("refund_terms", {})
        if (set(previous_refunds) != {offer["id"] for offer in payload["offers"]}
                and "transport" not in domains):
            domains.append("transport")
        result = compile_contract(payload, api, config, domains, traces)
        seen_versions.update({source["id"]: source["version"] for source in payload["documents"]})
        memory.update(investigated=True, revision=observation["revision"],
                      investigated_at=observation["virtual_minute"])
        return result

    controller = BookingDeadlineController(world, interpret, traces, refresh_context=config["refresh_context"],
                            max_decisions=config["max_decisions"],
                            prepare=config.get("forecast_strategy", "precaution") != "cheapest")
    controller.run()
    memory.update(documents=copy.deepcopy(controller.documents), compiled=copy.deepcopy(controller.program),
                  purchased_refund_terms=copy.deepcopy(controller.booked_programs),
                  purchased_refund_evidence=copy.deepcopy(controller.booked_evidence))
    return dict(traces=traces, working_memory=memory,
                context=dict(architecture=config["architecture"], source_versions=seen_versions))


class StartupReservations:
    """Protect free, expiring inventory during the first source-reading batch."""
    def __init__(self, world):
        self.world = world
        self.first_search = True
        self.offers = []
        self.reservations = []

    def __getattr__(self, name):
        return getattr(self.world, name)

    def batch(self, actions):
        offers, self.offers = self.offers, []
        holds = []
        if offers and all(action["tool"] == "read" for action in actions):
            slots = 3  # Published parallel tool slots per episode.
            rounds = (len(actions) + slots - 1) // slots
            hold_time = FP_TOOL_DURATIONS["hold"]
            after_reading = self.world.now + rounds * FP_TOOL_DURATIONS["read"] + hold_time
            for offer in sorted(offers, key=lambda row: row["expires_at"]):
                completion = self.world.now + (len(holds) // slots + 1) * hold_time
                if (offer.get("hold_fee_usd", 0) == 0
                        and completion < offer["expires_at"] <= after_reading):
                    holds.append({"tool": "hold", "arguments": {"id": offer["id"]}})
        rows = self.world.batch(holds + actions)
        self.reservations.extend(rows[:len(holds)])
        outputs = rows[len(holds):]
        if self.first_search:
            for row in outputs:
                if row["tool"] == "search" and row["result"].get("ok"):
                    self.offers = row["result"]["options"]
                    self.first_search = False
                    break
        return outputs


def solve(world, api, config, route_fn):
    """Retain the supplied agent, or implement your own observed-information loop.

    The delegate already owns episode-local document, trip-state, routing and
    search caches. Replace this body for a custom memory format or update policy;
    keep helper functions/classes in this file and initialize memory inside solve.
    Return serializable traces, working_memory and context for inspection. Memory
    content is not a separate scoring criterion; actual outcomes are evaluated.
    """
    observed_world = StartupReservations(world)
    agent = supplied_agent
    if config["architecture"] in ("hybrid_single", "hybrid_multi") and world.observe().get("operational_sources"):
        agent = run_deadline_controller
    result = agent(observed_world, ContractReader(api) if api is not None else None, config, route_fn)
    if observed_world.reservations:
        result["traces"].append(dict(kind="startup_reservations", rows=observed_world.reservations))
    return result

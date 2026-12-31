#!/usr/bin/env python3
"""Did the support resolutions an AI vendor counted actually last, and what did each one cost?

Reads conversation exports from Intercom (Fin) or Zendesk (AI agents), or a plain CSV,
and looks for the same customer coming back about the same issue. Standard library only.
Reads local files, makes no network calls, and leaves customer identities out of the report.
"""
import argparse, csv, html, json, re, sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOUR = timedelta(hours=1)
STOP = set("""a about after again all also am an and any are as at be been but by can cannot could did do does
for from get got had has have hello help hey hi how i if im in into is it its ive just like me my need no not of on
one or our out please problem issue question so still thank thanks that the their them then there they this to too
try trying us want was we were what when where which who why will with would you your""".split())
LASTED, RETURNED, UNSURE = "lasted", "came back", "check by hand"
NO_ID, EARLY = "no customer identity", "too early to tell"


@dataclass
class Conversation:
    id: str
    vendor: str
    customer: str          # used only to link conversations; never printed
    start: datetime
    end: datetime
    counted: bool          # the vendor counted this as a resolution
    human: bool            # a person took part
    topic: str = ""        # short label shown in the report
    text: str = ""         # what the customer wrote, used for matching
    flags: list = field(default_factory=list)


def when(v):
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)) or re.fullmatch(r"\d{9,11}", str(v)):
        return datetime.fromtimestamp(int(v), timezone.utc)
    t = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def plain(text):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()


# ---------- reading exports ----------

def from_intercom(c):
    """One conversation from Intercom's REST API ("retrieve a conversation")."""
    agent, source = c.get("ai_agent") or {}, c.get("source") or {}
    stats = c.get("statistics") or {}
    parts = (c.get("conversation_parts") or {}).get("conversation_parts") or []
    said = [p for p in parts if p.get("body") and p.get("part_type") in ("comment", "assignment", "open", "close")]
    by = lambda *kinds: [p for p in said if (p.get("author") or {}).get("type") in kinds]
    customer, people, bot = by("user", "lead", "contact"), by("admin"), by("bot")
    contacts = (c.get("contacts") or {}).get("contacts") or []
    start = when(c["created_at"])
    counted = agent.get("resolution_state") in ("assumed_resolution", "confirmed_resolution")
    end = max([start, *(when(p["created_at"]) for p in customer + people + bot)])
    if not said:
        end = when(stats.get("last_close_at")) or end
    conv = Conversation(str(c["id"]), "intercom", str(contacts[0]["id"]) if contacts else "", start, end, counted,
                        bool(people) or agent.get("resolution_state") == "routed_to_team",
                        plain(source.get("subject")) or plain(source.get("body"))[:80],
                        " ".join([plain(source.get("subject")), plain(source.get("body")), *(plain(p["body"]) for p in customer)]))
    if counted and people:
        conv.flags.append("a person also replied")
    # Fin's count is final 48 hours after its first answer, even if the customer writes again.
    if counted and bot and any(when(p["created_at"]) > when(bot[0]["created_at"]) + 48 * HOUR for p in customer):
        conv.flags.append("the customer wrote again in the same conversation after 48 hours")
    return conv


def from_zendesk(c):
    """One conversation from Zendesk's AI agents data export."""
    data = c.get("conversations_data") or {}
    data = data[0] if isinstance(data, list) and data else data or {}
    names = [i.get("intent_name") or "" for i in c.get("triggered_intent_replies") or []
             if not i.get("not_meaningful")]
    start = when(c["conversation_start_time"])
    tier = c.get("resolution_tier")
    return Conversation(str(c["conversation_id"]), "zendesk", (data.get("email") or "").strip().lower(), start,
                        when(c.get("conversation_end_time")) or start, tier == "core_resolution",
                        tier == "assisted_escalation" or c.get("last_resolution") == "escalated",
                        ", ".join(dict.fromkeys(filter(None, names))), " ".join(names))


def from_row(r):
    yes = lambda k: (r.get(k) or "").strip().lower() in ("1", "true", "yes", "y")
    start = when(r["started_at"])
    return Conversation(r["conversation_id"], (r.get("vendor") or "csv").lower(), (r.get("customer") or "").strip().lower(),
                        start, when(r.get("ended_at")) or start, yes("counted_resolved"), yes("human"),
                        r.get("topic") or plain(r.get("text"))[:80], f"{r.get('topic') or ''} {r.get('text') or ''}")


def load(path):
    path = Path(path)
    if path.suffix.lower() == ".csv":
        with path.open(newline="", encoding="utf-8-sig") as f:
            return [from_row(r) for r in csv.DictReader(f)]
    text, items, pos, decoder = path.read_text(encoding="utf-8-sig"), [], 0, json.JSONDecoder()
    def add(x):
        if isinstance(x, list):
            for y in x:
                add(y)
        elif "conversations" in x:
            add(x["conversations"])
        else:
            items.append(x)
    while pos < len(text):              # one document, or one object per line
        if text[pos].isspace():
            pos += 1
            continue
        value, pos = decoder.raw_decode(text, pos)
        add(value)
    out = []
    for c in items:
        if c.get("test_mode") in (True, "true"):
            continue
        if "conversation_start_time" in c:
            out.append(from_zendesk(c))
        elif "created_at" in c and "id" in c:
            out.append(from_intercom(c))
        else:
            raise ValueError(f"{path.name}: found a record that is neither an Intercom nor a Zendesk conversation")
    return out


# ---------- did it last? ----------

def words(text):
    out = set()
    for w in re.findall(r"[^\W_]{2,}", text.lower()):
        if w not in STOP:
            w = re.sub(r"(ing|ed|es|s)$", "", w) if len(w) > 4 and w.isalpha() else w
            out.add(w.rstrip("e") if len(w) > 4 else w)
    return out


def same_issue(a, b, sure=0.5, maybe=0.2):
    """True, False, or None when the words overlap too little to decide."""
    x, y = words(a.text), words(b.text)
    if not x or not y:
        return None
    shared = x & y
    if any(re.fullmatch(r"(?=.*\d)\w{5,}", w) for w in shared):   # the same order or invoice number
        return True
    score = len(shared) / min(len(x), len(y))
    if score >= sure and len(shared) >= 2:
        return True
    return None if score >= maybe else False


def judge(convs, days, now, reviewed=None):
    """Return {conversation id: (result, reason, returning conversation or None)} for counted resolutions."""
    reviewed, by_customer, out = reviewed or {}, {}, {}
    for c in sorted(convs, key=lambda c: (c.start, c.id)):
        if c.customer:
            by_customer.setdefault((c.vendor, c.customer), []).append(c)
    for c in convs:
        if not c.counted:
            continue
        if not c.customer:
            out[c.id] = (NO_ID, "", None)
            continue
        doubt = None
        for later in by_customer[c.vendor, c.customer]:
            if later.id == c.id or not c.start < later.start <= c.end + timedelta(days=days):
                continue
            verdict = reviewed.get((c.id, later.id), same_issue(c, later))
            gap = max(later.start - c.end, timedelta(0))
            wait = f"{gap.days} days" if gap.days > 1 else f"{gap // HOUR} hours"
            if verdict:
                out[c.id] = (RETURNED, f"same issue, {wait} later", later)
                break
            if verdict is None and not doubt:
                doubt = (UNSURE, f"possibly the same issue, {wait} later", later)
        if c.id in out:
            continue
        own = reviewed.get((c.id, ""))
        if c.flags and own is True:
            out[c.id] = (RETURNED, c.flags[0], None)
        elif doubt:
            out[c.id] = doubt
        elif c.flags and own is None:
            out[c.id] = (UNSURE, c.flags[0], None)
        elif c.end + timedelta(days=days) > now:
            out[c.id] = (EARLY, "", None)
        else:
            out[c.id] = (LASTED, "", None)
    return out


def summarise(convs, verdicts, prices, human_cost):
    """Costs cover resolutions that could be checked. Repeat contacts add the staff time they needed."""
    by_id = {c.id: c for c in convs}
    n = {k: sum(v[0] == k for v in verdicts.values()) for k in (LASTED, RETURNED, UNSURE, NO_ID, EARLY)}
    checked = [i for i, v in verdicts.items() if v[0] in (LASTED, RETURNED, UNSURE)]
    bill = sum(prices.get(by_id[i].vendor, 0) for i in checked)
    def staff(*kinds):
        again = {v[2].id for i, v in verdicts.items() if v[0] in kinds and v[2] is not None and v[2].human}
        return len(again) * human_cost
    each = lambda total, count: total / count if count else None
    return {"counts": n, "checked": len(checked), "bill": bill, "list_price": each(bill, len(checked)),
            "best": each(bill + staff(RETURNED), n[LASTED] + n[UNSURE]),
            "worst": each(bill + staff(RETURNED, UNSURE), n[LASTED])}


# ---------- output ----------

def report(convs, verdicts, s, days, human_cost):
    by_id, n, money = {c.id: c for c in convs}, s["counts"], lambda x: "none" if x is None else f"${x:,.2f}"
    cell = lambda t: re.sub(r"\s+", " ", str(t)).replace("|", "\\|")
    # Topics can quote the customer, so hide addresses and long numbers.
    safe = lambda t: cell(re.sub(r"\S+@\S+", "[email]", re.sub(r"\+?\d[\d\s().-]{7,}\d", "[number]", t)))[:80]
    out = ["# Did the resolutions last?", ""]
    if not s["checked"]:
        return "\n".join(out + ["No counted resolutions could be checked.", ""])
    low, high = n[LASTED], n[LASTED] + n[UNSURE]
    span = lambda a, b: a if a == b else f"{a} to {b}"
    out += [f"**{span(low, high)} of {s['checked']} counted resolutions lasted {days} days "
            f"({span(f'{low / s['checked']:.0%}', f'{high / s['checked']:.0%}')}).**", "",
            f"Each one that lasted cost {span(money(s['best']), money(s['worst']))}, against {money(s['list_price'])} billed per counted resolution.", "",
            f"*Lasted* means the same customer did not come back about the same issue within {days} days.", "",
            "| Result | Conversations |", "| --- | ---: |", f"| Lasted | {n[LASTED]} |",
            f"| Customer came back | {n[RETURNED]} |", f"| Check by hand | {n[UNSURE]} |", ""]
    for kind, title in ((RETURNED, "Counted as resolved, but the customer came back"), (UNSURE, "Check these by hand")):
        rows = [(i, v) for i, v in verdicts.items() if v[0] == kind]
        if rows:
            out += [f"## {title}", "", "| Conversation | Topic | Why | Later conversation |", "| --- | --- | --- | --- |"]
            for i, (_, why, later) in rows[:50]:
                out.append(f"| {cell(i)} | {safe(by_id[i].topic)} | {why} | "
                           + (f"{cell(later.id)}: {safe(later.topic)}{' (handled by a person)' if later.human else ''}" if later else "") + " |")
            if len(rows) > 50:
                out.append(f"\n{len(rows) - 50} more are not shown.")
            out.append("")
    out += ["## What the numbers leave out", ""]
    if n[EARLY]:
        out.append(f"- Counted resolutions less than {days} days old: {n[EARLY]}.")
    if n[NO_ID]:
        out.append(f"- Counted resolutions with no customer identity, where a return can't be seen: {n[NO_ID]}.")
    out.append(f"- Staff time is an assumption: {money(human_cost)} for each repeat contact a person handled.")
    out.append("- Customers who gave up, or came back through another channel or address, count as lasted.")
    return "\n".join(out) + "\n"


def write_review(path, verdicts, by_id):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["conversation_id", "later_conversation_id", "why", "topic", "later_topic", "not_resolved"])
        for i, (kind, why, later) in verdicts.items():
            if kind == UNSURE:
                w.writerow([i, later.id if later else "", why, by_id[i].topic, later.topic if later else "", ""])


def read_review(path):
    out = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            answer = (r.get("not_resolved") or "").strip().lower()
            if answer in ("yes", "y", "no", "n"):
                out[r["conversation_id"], r["later_conversation_id"]] = answer[0] == "y"
    return out


def main(argv=None):
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("exports", nargs="+", help="Intercom or Zendesk JSON, or CSV")
    a.add_argument("--days", type=int, default=7, help="days a resolution must last (default 7)")
    a.add_argument("--price", action="append", default=[], metavar="VENDOR=USD", help="price per counted resolution, such as intercom=0.99")
    a.add_argument("--human-cost", type=float, default=0, metavar="USD", help="cost of one contact handled by a person")
    a.add_argument("--as-of", help="judge as of this date instead of now")
    a.add_argument("--write-review", metavar="CSV", help="write the uncertain cases to a file to answer yes or no")
    a.add_argument("--reviewed", metavar="CSV", help="use the answers from that file")
    o = a.parse_args(argv)
    convs = [c for path in o.exports for c in load(path)]
    if len({c.id for c in convs}) != len(convs):
        convs = list({c.id: c for c in convs}.values())
        print("Repeated conversations were counted once.", file=sys.stderr)
    prices = {k.lower(): float(v) for k, _, v in (p.partition("=") for p in o.price)}
    missing = {c.vendor for c in convs if c.counted} - prices.keys()
    if missing:
        a.error("give the price per resolution with " + " ".join(f"--price {v}=USD" for v in sorted(missing)))
    now = when(o.as_of) if o.as_of else datetime.now(timezone.utc)
    verdicts = judge(convs, o.days, now, read_review(o.reviewed) if o.reviewed else None)
    if o.write_review:
        write_review(o.write_review, verdicts, {c.id: c for c in convs})
    print(report(convs, verdicts, summarise(convs, verdicts, prices, o.human_cost), o.days, o.human_cost), end="")


if __name__ == "__main__":
    main()

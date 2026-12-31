import csv, json, subprocess, sys, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import resolution_check as rc

T0 = datetime(2026, 11, 2, 9, tzinfo=timezone.utc)
at = lambda d: int((T0 + timedelta(days=d)).timestamp())
iso = lambda d: (T0 + timedelta(days=d)).isoformat(timespec="milliseconds")


def intercom(i, who, day, text, state="assumed_resolution", extra=()):
    """extra: (author type, day, text) replies after Fin's first answer."""
    parts = [("bot", day + 0.001, "<p>Here is an article.</p>"), *extra]
    return {"id": str(i), "created_at": at(day), "contacts": {"contacts": [{"id": who}] if who else []},
            "source": {"subject": "", "body": f"<p>{text}</p>"}, "ai_agent_participated": True,
            "ai_agent": {"resolution_state": state}, "statistics": {"last_close_at": at(day + 0.1)},
            "conversation_parts": {"conversation_parts": [
                {"part_type": "comment", "author": {"type": a}, "created_at": at(d), "body": b} for a, d, b in parts]}}


def zendesk(i, email, day, intents, tier="core_resolution"):
    return {"conversation_id": i, "conversation_start_time": iso(day), "conversation_end_time": iso(day + 0.01),
            "conversations_data": {"email": email}, "resolution_tier": tier, "test_mode": False,
            "triggered_intent_replies": [{"intent_name": "Greeting", "not_meaningful": True},
                                         *({"intent_name": n, "not_meaningful": False} for n in intents)]}


SAMPLE = [
    intercom(1, "a", 0, "My refund for order 48213 has not arrived"),
    intercom(2, "a", 5, "Where is the money for order 48213?", "routed_to_team", [("admin", 5.1, "Looking into it")]),
    intercom(3, "b", 0, "How do I reset my password?", "confirmed_resolution"),
    intercom(4, "b", 3, "Can I add a second user to my plan?"),
    intercom(5, "c", 1, "The app crashes when I export a report"),
    intercom(6, "c", 10, "Export report crashes the app again"),
    intercom(7, "d", 1, "Change delivery address"),
    intercom(8, "d", 4, "Delivery still going to wrong place, driver called neighbour yesterday evening", "routed_to_team", [("admin", 4.1, "Sorry")]),
    intercom(9, "e", 2, "Cancel my subscription", extra=[("user", 5, "I was charged anyway")]),
    intercom(10, "", 2, "Opening hours"),
    intercom(11, "f", 26, "Update my card"),
    intercom(12, "g", 3, "Talk to a person", "routed_to_team", [("admin", 3.1, "Hi")]),
]
PLAIN = ["--price", "intercom=0.99", "--human-cost", "5", "--as-of", (T0 + timedelta(days=30)).isoformat()]


def run(data, *args):
    with tempfile.TemporaryDirectory() as d:
        f = Path(d, "export.json")
        f.write_text(json.dumps({"type": "conversation.list", "conversations": data}))
        r = subprocess.run([sys.executable, str(ROOT / "resolution_check.py"), str(f), *args], capture_output=True, text=True)
    return r


class Intercom(unittest.TestCase):
    def setUp(self):
        self.convs = [rc.from_intercom(c) for c in SAMPLE]
        self.now = T0 + timedelta(days=30)

    def results(self, **k):
        return {i: v[0] for i, v in rc.judge(self.convs, k.pop("days", 7), self.now, **k).items()}

    def test_known_answers(self):
        self.assertEqual(self.results(), {
            "1": rc.RETURNED,    # same order number
            "3": rc.LASTED,      # came back about something else
            "4": rc.LASTED, "5": rc.LASTED,  # returned after 9 days, outside the window
            "6": rc.LASTED,
            "7": rc.UNSURE,      # some shared words
            "9": rc.UNSURE,      # wrote again in the same conversation after 48 hours
            "10": rc.NO_ID, "11": rc.EARLY})

    def test_longer_window(self):
        self.assertEqual(self.results(days=14)["5"], rc.RETURNED)

    def test_review_answers_are_used(self):
        r = self.results(reviewed={("7", "8"): True, ("9", ""): False})
        self.assertEqual((r["7"], r["9"]), (rc.RETURNED, rc.LASTED))

    def test_cost(self):
        v = rc.judge(self.convs, 7, self.now)
        s = rc.summarise(self.convs, v, {"intercom": 0.99}, 5)
        self.assertEqual(s["checked"], 7)
        self.assertAlmostEqual(s["best"], (7 * 0.99 + 5) / 6)     # both uncertain ones lasted
        self.assertAlmostEqual(s["worst"], (7 * 0.99 + 10) / 4)   # neither did
        self.assertAlmostEqual(s["list_price"], 0.99)

    def test_person_replying_is_flagged(self):
        c = rc.from_intercom(intercom(1, "a", 0, "Refund", extra=[("admin", 0.1, "I fixed this")]))
        self.assertEqual(rc.judge([c], 7, self.now)["1"][0], rc.UNSURE)


class Zendesk(unittest.TestCase):
    def test_only_verified_resolutions_count(self):
        convs = [rc.from_zendesk(c) for c in (
            zendesk("z1", "A@x.com", 0, ["Refund status"]), zendesk("z2", "a@x.com", 2, ["Refund status"], "assisted_escalation"),
            zendesk("z3", "b@x.com", 0, ["Refund status"], "contained_resolution"), zendesk("z4", None, 0, ["Refund status"]))]
        v = rc.judge(convs, 7, T0 + timedelta(days=30))
        self.assertEqual({i: x[0] for i, x in v.items()}, {"z1": rc.RETURNED, "z4": rc.NO_ID})


class CommandLine(unittest.TestCase):
    def test_report_and_privacy(self):
        data = [*SAMPLE, intercom(20, "zoe-id", 0, "Refund zoe@example.com or call +1 415 555 0100"),
                intercom(21, "zoe-id", 1, "Refund zoe@example.com")]
        r = run(data, *PLAIN)
        self.assertEqual(r.returncode, 0, r.stderr)
        for secret in ("zoe@example.com", "555 0100", "zoe-id"):
            self.assertNotIn(secret, r.stdout)

    def test_price_is_required(self):
        self.assertIn("--price intercom=USD", run(SAMPLE).stderr)

    def test_unknown_format_is_refused(self):
        self.assertIn("neither", run([{"foo": 1}], *PLAIN).stderr)

    def test_review_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d, "r.csv")
            run(SAMPLE, *PLAIN, "--write-review", str(f))
            rows = list(csv.DictReader(f.open()))
            self.assertEqual([r["conversation_id"] for r in rows], ["7", "9"])
            with f.open("w", newline="") as h:
                w = csv.DictWriter(h, rows[0].keys()); w.writeheader()
                w.writerows({**r, "not_resolved": "yes"} for r in rows)
            self.assertIn("**4 of 7", run(SAMPLE, *PLAIN, "--reviewed", str(f)).stdout)

    def test_plain_csv(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d, "c.csv")
            f.write_text("conversation_id,customer,started_at,counted_resolved,human,topic\n"
                         "1,a,2026-11-01T10:00:00Z,yes,no,Broken invoice download\n2,a,2026-11-03T10:00:00Z,no,yes,Invoice download broken\n")
            v = rc.judge(rc.load(f), 7, T0 + timedelta(days=30))
        self.assertEqual(v["1"][0], rc.RETURNED)


if __name__ == "__main__":
    unittest.main()

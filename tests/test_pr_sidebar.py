import unittest
from urllib.parse import parse_qs, urlencode, urlsplit

import review

VIEWER = {"uuid": "{self}"}


def pr(number, **values):
    return {"id": number, "state": "OPEN", "title": "Fixture PR", "author": {"display_name": "Test"}, **values}


class FakeBitbucket:
    def __init__(self):
        self.queries = []
        self.status_queries = []
        self.rows = [
            pr(1, participants=[{"user": VIEWER, "role": "REVIEWER", "state": "changes_requested"},
                                {"role": "REVIEWER", "approved": True}], reviewers=[VIEWER, {}]),
            pr(2, participants=[{"role": "REVIEWER", "approved": True}]),
            pr(3, reviewers=[{}], participants=[]), pr(4, participants=[]), pr(5),
            {**pr(6), "state": "MERGED"},
        ]

    def request(self, path):
        if path == "/user":
            return VIEWER
        parsed = urlsplit(path)
        query = parse_qs(parsed.query)
        self.queries.append(query)
        number, size = int(query["page"][0]), int(query["pagelen"][0])
        if size > 50:
            raise AssertionError("Requested more than Bitbucket can return")
        next_query = {**query, "page": [str(number + 1)]}
        return {"values": self.rows[(number - 1) * size:number * size],
                "next": parsed.path + "?" + urlencode(next_query, doseq=True) if number * size < len(self.rows) else None}

    def pages(self, path):
        self.status_queries.append(path)
        if path.endswith("/1/statuses"):
            return iter([{"state": "SUCCESSFUL"}])
        if path.endswith("/2/statuses"):
            return iter([{"state": "FAILED"}])
        return iter([])


class SidebarTests(unittest.TestCase):
    def test_sidebar_keeps_ci_separate_from_review_votes(self):
        api = FakeBitbucket()
        result = review.list_prs(api, {"repo": "workspace/repo"}, "review", 1)
        rows = result["rows"]
        self.assertFalse(result["next"])
        self.assertEqual(api.status_queries, [])
        ci = review.list_ci(api, "workspace/repo", [r["id"] for r in rows])
        self.assertEqual([(r["id"], ci[str(r["id"])], r["review"]["state"]) for r in rows], [
            (1, "passed", "request-changes"), (2, "failed", "approve"), (3, "none", "waiting"),
            (4, "none", "unassigned"), (5, "none", "unknown"),
        ])
        self.assertEqual(rows[0]["review"], {"state": "request-changes", "approvals": 1, "changes": 1,
                                              "assigned": 2, "mine": "request-changes"})
        self.assertEqual(rows[1]["review"]["assigned"], 1)
        self.assertEqual(api.queries[0]["q"], ['state = "OPEN" AND reviewers.uuid = "{self}"'])
        self.assertEqual(api.queries[0]["page"], ["1"])
        self.assertEqual(api.queries[0]["fields"], ["+values.reviewers,+values.participants"])

    def test_each_app_page_combines_up_to_100_prs_in_order(self):
        api = FakeBitbucket()
        api.rows = [pr(i, source={"commit": {"hash": str(i)}}) for i in range(1, 104)]
        context = {"repo": "workspace/repo"}
        first = review.list_prs(api, context, "all", 1)
        self.assertEqual([row["id"] for row in first["rows"]], list(range(1, 101)))
        self.assertEqual(first["rows"][-1]["head"], "100")
        self.assertTrue(first["next"])
        second = review.list_prs(api, context, "all", 2)
        self.assertEqual([row["id"] for row in second["rows"]], [101, 102, 103])
        self.assertFalse(second["next"])
        self.assertEqual([query["page"] for query in api.queries], [["1"], ["2"], ["3"]])
        self.assertTrue(all(query["pagelen"] == ["50"] for query in api.queries))
        self.assertEqual(api.status_queries, [])

    def test_no_next_page_at_exactly_100_and_ci_batches_are_bounded(self):
        api = FakeBitbucket()
        api.rows = [pr(i) for i in range(1, 101)]
        first = review.list_prs(api, {"repo": "workspace/repo"}, "all", 1)
        self.assertEqual(len(first["rows"]), 100)
        self.assertFalse(first["next"])
        with self.assertRaisesRegex(review.ReviewError, "positive PR numbers"):
            review.list_ci(api, "workspace/repo", list(range(1, 14)))
        self.assertEqual(review.list_ci(api, "workspace/repo", [1, 1, 2]), {"1": "passed", "2": "failed"})

    def test_authored_filter_and_changes_requested_state_take_priority(self):
        api = FakeBitbucket()
        result = review.list_prs(api, {"repo": "workspace/repo"}, "mine", 1)
        self.assertEqual(api.queries[0]["q"], ['state = "OPEN" AND author.uuid = "{self}"'])
        self.assertTrue(result["rows"])
        participant = {"state": "needs-work", "approved": True, "user": VIEWER}
        self.assertEqual(review.participant_verdict(participant), "request-changes")
        self.assertEqual(review.reviewer_state(pr(1, participants=[participant]), VIEWER), "request-changes")


if __name__ == "__main__":
    unittest.main()

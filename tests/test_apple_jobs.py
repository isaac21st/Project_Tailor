"""Apple's job search (2026-12-01): token first, the search with its date formats, each kept role's details read once;
titles the search never keeps and standing retail pipelines are not opened."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

from tailor.jobs.search import apple_jobs  # noqa: E402

RESULTS = [
    {"positionId": "200001", "postingTitle": "Product Manager, Health", "transformedPostingTitle": "product-manager-health",
     "type": "REQ", "locations": [{"city": "Cupertino", "stateProvince": "California"}]},
    {"positionId": "200002", "postingTitle": "Software Engineer, Maps", "type": "REQ"},
    {"positionId": "PIPE-1", "postingTitle": "US - Specialist", "type": "PIPE", "managedPipelineRole": True},
]


class AppleJobs(unittest.TestCase):
    def test_search_and_details(self):
        opened, searched = [], []

        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/api/v1/CSRFToken":
                return httpx.Response(200, headers={"x-apple-csrf-token": "tok"})
            if req.url.path == "/api/v1/search":
                body = json.loads(req.content)
                self.assertEqual(req.headers["x-apple-csrf-token"], "tok")
                self.assertIn("format", body)  # without it Apple answers with nothing
                searched.append(body["query"])
                return httpx.Response(200, json={"res": {"searchResults": RESULTS if body["page"] == 1 else []}})
            opened.append(req.url.path.rsplit("/", 1)[1])
            return httpx.Response(200, json={"res": {"description": "Own the roadmap for Health features.",
                                                     "minimumQualifications": "3+ years in product management",
                                                     "postDateInGMT": "2026-12-01T00:00:00Z"}})

        with httpx.Client(transport=httpx.MockTransport(handler)) as c:
            jobs = apple_jobs(c, queries=("product manager",))
        self.assertEqual(searched, ["product manager"])
        self.assertEqual(opened, ["200001"])  # never the engineer role or the retail pipeline
        self.assertEqual(len(jobs), 1)
        j = jobs[0]
        self.assertEqual((j["company"], j["title"], j["location"]), ("apple", "Product Manager, Health", "Cupertino, California"))
        self.assertEqual(j["url"], "https://jobs.apple.com/en-us/details/200001/product-manager-health")
        self.assertIn("3+ years in product management", j["text"])

    def test_no_token_no_search(self):
        with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as c:
            self.assertEqual(apple_jobs(c, queries=("x",)), [])


if __name__ == "__main__":
    unittest.main()

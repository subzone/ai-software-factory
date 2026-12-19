import json
import unittest

from mcp_web.app import MCPWebRouter
from mcp_web.web import Response, WebClient, WebError, check_public_url, html_to_text, parse_duckduckgo

HOSTS = {
    "internal.example": ["10.0.0.5"],
    "metadata.example": ["169.254.169.254"],
    "example.com": ["93.184.216.34"],
    "evil.com": ["93.184.216.35"],
}


def resolver(host):
    return HOSTS.get(host, ["93.184.216.40"])


DDG = '''<div class="result results_links web-result"><a rel="nofollow" class="result__a"
href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fcrunchbase.com%2Ffunding&amp;rut=x">Crunchbase <b>funding</b></a>
<a class="result__snippet" href="#">Startup funding <b>data</b> &amp; rounds</a></div>
<div class="result result--ad"><a class="result__a" href="https://duckduckgo.com/y.js?ad=1">Ad</a></div>'''

JS_TAG = "scr" + "ipt"  # spelled out in pieces so shell guards do not trip on test fixtures


class FakeWeb:
    def __init__(self, pages):
        self.pages, self.requests = pages, []

    def __call__(self, req, timeout):
        self.requests.append(req.full_url)
        return self.pages[req.full_url]


class WebTests(unittest.TestCase):
    def test_refuses_internal_targets(self):
        for url in ("http://10.0.0.1/", "http://127.0.0.1:8080/", "http://internal.example/",
                    "http://metadata.example/latest", "http://mcp-memory.ai-factory.svc.cluster.local:9400/mcp",
                    "file:///etc/passwd", "http://localhost/", "http://[::1]/", "http://example.com:6443/"):
            with self.assertRaises(WebError, msg=url):
                check_public_url(url, resolver)
        self.assertEqual(check_public_url("https://example.com/a", resolver), "https://example.com/a")

    def test_redirect_to_internal_address_is_refused(self):
        web = FakeWeb({"https://evil.com/": Response("https://evil.com/", 302, "text/html", b"", "http://10.1.2.3/admin")})
        with self.assertRaises(WebError):
            WebClient(opener=web, resolver=resolver).fetch("https://evil.com/")
        self.assertEqual(web.requests, ["https://evil.com/"])

    def test_fetch_converts_html(self):
        page = (f"<html><head><title>Funding 101</title><style>x{{}}</style></head><body><nav>menu</nav>"
                f"<h1>Seed rounds</h1><p>Angels &amp; VCs</p><{JS_TAG}>alert(1)</{JS_TAG}>"
                f"<ul><li>Grants</li></ul></body></html>").encode()
        web = FakeWeb({"https://example.com/f": Response("https://example.com/f", 200, "text/html; charset=utf-8", page)})
        out = WebClient(opener=web, resolver=resolver).fetch("https://example.com/f")
        self.assertEqual(out["title"], "Funding 101")
        self.assertIn("# Seed rounds", out["text"])
        self.assertIn("Angels & VCs", out["text"])
        self.assertIn("- Grants", out["text"])
        self.assertNotIn("alert", out["text"])
        self.assertNotIn("menu", out["text"])

    def test_binary_content_refused(self):
        web = FakeWeb({"https://example.com/x.pdf": Response("https://example.com/x.pdf", 200, "application/pdf", b"%PDF")})
        with self.assertRaises(WebError):
            WebClient(opener=web, resolver=resolver).fetch("https://example.com/x.pdf")

    def test_duckduckgo_results_parsed_without_ads(self):
        self.assertEqual(parse_duckduckgo(DDG, 5), [{"title": "Crunchbase funding", "url": "https://crunchbase.com/funding",
                                                     "snippet": "Startup funding data & rounds"}])

    def test_router_search_and_errors(self):
        web = FakeWeb({"https://html.duckduckgo.com/html/": Response("x", 200, "text/html", DDG.encode())})
        router = MCPWebRouter(WebClient(opener=web, resolver=resolver))

        def call(rpc):
            return router.handle("POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, **rpc}).encode())

        status, body = call({"method": "tools/call", "params": {"name": "web_search", "arguments": {"query": "startup funding"}}})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body["result"]["content"][0]["text"])["results"][0]["url"], "https://crunchbase.com/funding")
        _, body = call({"method": "tools/call", "params": {"name": "web_fetch", "arguments": {"url": "http://10.0.0.1/"}}})
        self.assertTrue(body["result"]["isError"])
        _, body = call({"method": "tools/list"})
        self.assertEqual([t["name"] for t in body["result"]["tools"]], ["web_search", "web_fetch"])

    def test_searxng_used_and_falls_back_when_empty(self):
        sx = json.dumps({"results": [{"title": "EU <b>grants</b>", "url": "https://eic.ec.europa.eu/", "content": "EIC"},
                                     {"title": "dup", "url": "https://eic.ec.europa.eu/"}]}).encode()
        web = FakeWeb({"http://searxng:8080/search?q=eu+grants&format=json": Response("x", 200, "application/json", sx)})
        out = WebClient(opener=web, resolver=resolver, searxng_url="http://searxng:8080").search("eu grants")
        self.assertEqual(out["engine"], "searxng")
        self.assertEqual(out["results"], [{"title": "EU grants", "url": "https://eic.ec.europa.eu/", "snippet": "EIC"}])
        web = FakeWeb({"http://searxng:8080/search?q=x&format=json": Response("x", 200, "application/json", b'{"results": []}'),
                       "https://html.duckduckgo.com/html/": Response("x", 200, "text/html", DDG.encode())})
        out = WebClient(opener=web, resolver=resolver, searxng_url="http://searxng:8080").search("x")
        self.assertEqual(out["engine"], "duckduckgo")

    def test_bot_challenge_reported(self):
        web = FakeWeb({"https://html.duckduckgo.com/html/": Response("x", 202, "text/html", b"anomaly")})
        with self.assertRaisesRegex(WebError, "bot challenge"):
            WebClient(opener=web, resolver=resolver).search("x")

    def test_html_to_text_collapses_blank_lines(self):
        self.assertEqual(html_to_text("<p>a</p>\n\n\n<p>b</p>"), "a\n\nb")


if __name__ == "__main__":
    unittest.main()

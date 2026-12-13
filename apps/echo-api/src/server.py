from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json

from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest


REGISTRY = CollectorRegistry()
REQUESTS = Counter(
    "echo_api_http_requests_total", "Completed GET / responses.", registry=REGISTRY
)
LATENCY = Histogram(
    "echo_api_http_request_duration_seconds", "Time to serve GET /.", registry=REGISTRY
)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/":
            with LATENCY.time():
                self.send_json({"app": "echo-api", "version": "v3"})
            REQUESTS.inc()
        elif self.path == "/health":
            self.send_json({"status": "ok"})
        elif self.path == "/metrics":
            self.send_body(generate_latest(REGISTRY), CONTENT_TYPE_LATEST)
        else:
            self.send_error(404)

    def send_json(self, payload):
        self.send_body(json.dumps(payload).encode(), "application/json")

    def send_body(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()

"""Lightweight gzip compression for IronWolf dashboard HTML responses."""
import gzip
from flask import Flask, request

_original_process_response = Flask.process_response

def _process_response_with_gzip(self, response):
    response = _original_process_response(self, response)
    if self.name != "ironwolf_dashboard":
        return response
    if request.method == "HEAD" or response.direct_passthrough:
        return response
    if response.status_code in (204, 304) or response.headers.get("Content-Encoding"):
        return response
    if response.headers.get("Content-Range"):
        return response
    if "gzip" not in request.headers.get("Accept-Encoding", "").lower():
        return response
    if response.mimetype not in {"text/html", "application/json", "text/plain", "text/css", "application/javascript"}:
        return response
    payload = response.get_data()
    if len(payload) < 1024:
        return response
    compressed = gzip.compress(payload, compresslevel=5, mtime=0)
    if len(compressed) >= len(payload):
        return response
    response.set_data(compressed)
    response.headers["Content-Encoding"] = "gzip"
    response.headers.add("Vary", "Accept-Encoding")
    return response

Flask.process_response = _process_response_with_gzip

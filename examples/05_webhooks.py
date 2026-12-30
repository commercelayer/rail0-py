"""A webhook endpoint that checks the signature, on the standard library's server.

    RAIL0_WEBHOOK_SECRET=... python examples/05_webhooks.py

The secret is the ``shared_secret`` that ``client.webhooks.create`` returned.
"""

import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

from rail0 import (
    WEBHOOK_SIGNATURE_HEADER,
    WEBHOOK_SIGNATURE_PREVIOUS_HEADER,
    WEBHOOK_TIMESTAMP_HEADER,
    verify_webhook_signature,
)

SECRET = os.environ["RAIL0_WEBHOOK_SECRET"]


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        # The raw bytes: the signature does not survive a parse and a re-serialization.
        body = self.rfile.read(int(self.headers["Content-Length"]))
        valid = verify_webhook_signature(
            body=body,
            signature=self.headers[WEBHOOK_SIGNATURE_HEADER],
            # Sent after a rotation, signed with the old secret: deliveries keep verifying here
            # until the new one is deployed.
            previous_signature=self.headers[WEBHOOK_SIGNATURE_PREVIOUS_HEADER],
            timestamp=self.headers[WEBHOOK_TIMESTAMP_HEADER],
            secret=SECRET,
        )
        if valid:
            event = json.loads(body)
            # An event can arrive twice: its id is the key to recognize it.
            print(event["id"], event["topic"])
        self.send_response(204 if valid else 401)
        self.end_headers()


HTTPServer(("127.0.0.1", 8000), Handler).serve_forever()

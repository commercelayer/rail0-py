# rail0

Python SDK for the [RAIL0](https://github.com/commercelayer/rail0) stablecoin payment gateway: a typed client for its REST API, plus the client-side signing of authorizations (EIP-3009) and transactions (EIP-1559). It follows the [TypeScript SDK](https://github.com/commercelayer/rail0-ts), with Python names.

Requires Python 3.11 or later. The client is synchronous.

## Installation

The package is not on PyPI yet:

```bash
pip install git+https://github.com/commercelayer/rail0-py
```

## Quick start

Every `/payments` route needs a session, and each party acts from its own: the **buyer** creates and signs the payment, the **merchant** authorizes and captures it. So a flow has two clients.

```python
from rail0 import Rail0Client, address_from_private_key, sign_payment, sign_transaction

buyer = Rail0Client("https://api.rail0.xyz")
merchant = Rail0Client("https://api.rail0.xyz")
buyer.auth.login(BUYER_KEY, "api.rail0.xyz")
merchant.auth.login(MERCHANT_KEY, "api.rail0.xyz")

# 1. The buyer creates the payment and signs it.
created = buyer.payments.create(
    {
        "chain_id": 5042002,
        "mode": "authorize",
        "amount": "50.00",
        "token": "0x3600000000000000000000000000000000000000",
        "payer": address_from_private_key(BUYER_KEY),
        "payee": address_from_private_key(MERCHANT_KEY),
    }
)
id = created["rail0_id"]
signature = sign_payment(BUYER_KEY, created, amount="50.00")
buyer.payments.sign(id, {"signature": signature.to_hex()})

# 2. The merchant authorizes: prepare, sign, submit.
payment = merchant.payments.get(id)
prepared = merchant.payments.authorize_prepare(id)
raw = sign_transaction(
    prepared["unsigned_transaction"], MERCHANT_KEY, payment=payment, operation="authorize"
)
merchant.payments.authorize(id, {"signed_transaction": raw})

# 3. Once it is confirmed, the merchant captures, all or in part.
prepared = merchant.payments.capture_prepare(id, "50.00")
raw = sign_transaction(
    prepared["unsigned_transaction"],
    MERCHANT_KEY,
    payment=payment,
    operation="capture",
    amount="50.00",
)
merchant.payments.capture(id, {"signed_transaction": raw})
```

Runnable scripts are in [`examples/`](examples): authorize and capture, charge, refund, dispute, webhooks, payouts.

Requests and answers are plain dicts, typed as `TypedDict`s: see [`requests.py`](rail0/resources/requests.py) and [`types.py`](rail0/resources/types.py).

## Payment lifecycle

Every on-chain operation is a **prepare** (returns an `unsigned_transaction`) and a **submit** (answers at once: wait with `payments.wait_until_settled`).

| Operation | Who | What it does |
| --- | --- | --- |
| `authorize` | merchant | Moves the funds to escrow |
| `charge` | merchant | Takes the payment in one step, without escrow (mode `charge`) |
| `capture` | merchant | Moves escrowed funds to the merchant, all or in part |
| `void` | merchant | Returns the escrow to the buyer, only before any capture |
| `release` | either | Returns what was not captured to the buyer, after the authorization expired |
| `refund` | merchant | Returns captured or charged funds, all or in part |
| `dispute`, `close_dispute` | buyer | Opens and closes a dispute. It moves no money |

A **refund** has two prepares: the first returns a `signing_payload`, the second takes its signature and returns the transaction ([example](examples/03_refund.py)).

A wallet that broadcasts by itself (MetaMask) reports the hash instead of submitting: `submit_by_hash`, `dispute_submit_by_hash`, `close_dispute_submit_by_hash`.

```python
payment = merchant.payments.wait_until_settled(id, timeout=300, interval=3)  # seconds
payment["status"], payment["last_error_code"]  # settled does not mean successful
```

It reads the payment until `in_flight` is false. Network errors, 429 and 5xx are tolerated until the timeout. Then it raises `WaitTimeoutError`, with the `last` payment read: the operation may still complete. `payouts.wait_until_settled` does the same until a payout is `confirmed` or `failed`.

An id is the payment's uuid or its `rail0_id`. Pass an `idempotency_key` to a create or a prepare that you may repeat: without it, a prepare repeated after the first transaction was sent opens a second one.

## Amounts

You **send** human decimals (`"50.00"`) and **read** base units (`"50000000"`). Filters and `min_amount` are in base units too.

```python
from rail0 import format_amount, to_base_units

to_base_units("1.50", 6)  # "1500000"
format_amount("1500000", 6)  # "1.5"
```

`to_base_units` refuses more decimals than the token has, trailing zeros aside. Payments carry their token's `decimals`.

## Signing

| Function | Signs |
| --- | --- |
| `sign_payment(key, payment, amount=)` | The buyer's authorization, from `payments.create` |
| `sign_refund(key, transaction, payment=, amount=)` | The merchant's authorization, from the first `refund_prepare` |
| `sign_transaction(unsigned, key, payment=, operation=, amount=)` | The transaction of any prepare |
| `sign_payout_transaction(unsigned, key, payout=, ...)` | The transfer of a payout |
| `sign_signing_payload(key, payload, payment=, amount=)` | Any `signing_payload` |
| `sign_transfer_with_authorization`, `sign_receive_with_authorization` | An EIP-3009 message of your own, unchecked |

**What the gateway prepares is checked before your key signs it.** A compromised or misconfigured endpoint could otherwise have it sign anything: an authorization for the whole balance, a capture instead of a void. The signers compare chain, sender, recipient, function, payment id and amount with the payment you hold and the amount you typed, and raise `RefusedToSignError` on the first difference, or when something cannot be compared. They add no request.

- `amount` is required for a capture and a refund. Pass it to `sign_payment` too.
- The recipient is compared with the payment's `rail0_contract`, which comes from the same gateway: pin the contract address yourself if you need more.
- `max_fee_wei` caps the network fee, on `sign_transaction`, `sign_payout_transaction` and the payout helpers. It is compared with gas limit × maximum fee per gas, in the base unit of the chain's native token. On Arc that is USDC with 18 decimals: `max_fee_wei=50000000000000000` is 0.05 USDC. Without it the fee is not checked.
- For a key that is not local (a KMS, a browser wallet), run the checks alone: `verify_signing_payload`, `verify_unsigned_transaction`, `verify_payout_transaction`.

## Client

```python
client = Rail0Client(
    "https://api.rail0.xyz",
    headers={},  # sent with every request
    timeout=30.0,  # seconds, for each attempt
    max_retries=0,  # extra attempts for READS, after a network error
    retry_delay=0.2,  # seconds, doubles each time
    retry_on_429=False,  # wait and repeat a rate-limited request
    retry_after_cap=60.0,  # the longest Retry-After to honor
    logger=None,  # called once per attempt
)
```

The client keeps its connections open: use it in a `with`, or `close()` it.

**A write is never repeated after a network error.** It may have been carried out although no answer came back: read the payment or the payout before sending it again. A success whose body is lost raises an `httpx.TransportError` instead of returning nothing, and one whose body is not what the call expects raises an `UnexpectedResponseError`.

`retry_on_429` covers writes too, because the gateway refuses those requests before running them. It is off by default since the wait blocks the caller.

`logger=debug_logger` prints every request with its bodies. Tokens, secrets, signatures and signed messages and transactions are masked. Use it only in development. A logger of your own gets the **real** bodies, secrets included. An exception it raises is ignored: it never changes the outcome of a request.

### Sessions

`auth.login(key, domain)` signs in and installs the token on the client. With a wallet elsewhere, build the text with `build_siwe_message` and pass its signature to `auth.verify`, which installs the token too. Use a client per signed-in wallet.

`auth.logout()` ends the client's session, `auth.revoke(token)` any token you hold, `auth.revoke_all(key, domain)` every session of a wallet.

### Sign-up

```python
client.auth.signup({"name": "Shop", "email": "shop@example.com", "address": wallet_address})
# The gateway emails a link, whatever the address: the token is what follows the "#".
session = client.auth.claim_with_key(
    WALLET_KEY, "api.rail0.xyz", token=token, terms_version="2026-01"
)
```

The claim is signed by the wallet the sign-up named. It creates the account and signs the client in, as `login` does. With a wallet elsewhere, sign a message with `CLAIM_STATEMENT` and pass it to `auth.claim`. Both calls are sent without the client's session. `signup` is a 404 where the gateway has sign-ups off.

### Errors

```python
from rail0 import Rail0ApiError

try:
    client.payments.capture_prepare(id, "50.00")
except Rail0ApiError as err:
    err.status  # 422
    err.code  # "amount_exceeds_capturable": branch on this one
    err.detail  # a sentence for the user, also str(err)
    err.hint  # what to do next, when the SDK knows it
    err.retry_after  # seconds, on a 429
    err.body  # the whole answer: payout_in_progress adds the payout_id, for example
```

An error that is not the gateway's own, such as a proxy's page, has the code `unknown_error`. Network failures and timeouts are `httpx` exceptions.

`UnexpectedResponseError` is a success the SDK cannot use: not JSON, not a list where one belongs, or an object without its `id` or `token`. It has `status`, `method` and `path`. After a write, the operation may have been carried out: read the resource back before repeating it.

### Lists

A list returns `{"data": [...], "meta": {...}}`, with `page`, `per_page`, `total` and `total_pages`. To read a whole collection, use `list_all` on payments and payouts. It reads by cursor, a page at a time, and takes the filters of `list` except `page`:

```python
for payment in client.payments.list_all(status=["authorized", "partially_captured"]):
    ...
```

`events.list_all(after=last_id)` yields the events after the last one you handled, and ends when none is waiting. To page payments or payouts by hand, start with `after=""` and pass `meta["next_cursor"]` until it is absent: without `after` there is no cursor.

`chains`, `tokens`, `payment_methods` and `analytics` return their answer as it is.

## Resources

| | |
| --- | --- |
| `client.auth` | `login`, `verify`, `get_nonce`, `prove_address`, `logout`, `revoke`, `revoke_all`, `signup`, `claim`, `claim_with_key` |
| `client.payments` | `create`, `list`, `list_all`, `get`, `wait_until_settled`, `update`, `sign`, `transactions`, `get_transaction`, `redrive`, `disputes`, the prepare and submit of each operation, and the generic `prepare`, `submit`, `submit_by_hash` |
| `client.disputes` | `list` |
| `client.payment_methods` | `list`: what a merchant accepts. No session needed |
| `client.accounts` | `get`, `update` |
| `client.wallets` | `list`, `get`, `create`, `update`, `delete`, `balances`, `add_token`, `remove_token`, `enable_token`, `disable_token` |
| `client.webhooks` | `list`, `create`, `get`, `update`, `delete`, `enable`, `disable`, `rotate_secret`, `reset_circuit`, `test`, `event_callbacks`, `redeliver` |
| `client.events` | `list`, `list_all`: the same events, to poll |
| `client.payout_destinations` | `list`, `create`, `get`, `update`, `delete`, `reserves`, `confirm`, `events` |
| `client.payouts` | `list`, `list_all`, `get`, `wait_until_settled`, `events`, `prepare`, `submit`, `resend`, `cancel`, `submit_by_hash`, `sign_and_submit`, `prepare_and_submit` |
| `client.analytics` | `summary`, `timeseries`, `breakdown` |
| `client.chains`, `client.tokens` | `list` |
| `client.health` | `get` |

`resolve_chain(client.chains.list(), "arc")` picks a chain by slug or id.

### Webhooks

```python
from rail0 import verify_webhook_signature

valid = verify_webhook_signature(
    body=raw_body,  # the bytes received, before any parsing
    signature=headers.get("X-Rail0-Signature"),
    previous_signature=headers.get("X-Rail0-Signature-Previous"),  # during a rotation
    timestamp=headers.get("X-Rail0-Timestamp"),
    secret=shared_secret,
)
```

It never raises: answer 401 when it is false. After `rotate_secret`, deliveries also carry `X-Rail0-Signature-Previous`, signed with the old secret for a while: with both headers passed, the delivery is valid under either secret ([example](examples/05_webhooks.py)).

### Payouts

```python
from rail0 import PayoutSubmitError

try:
    payout = client.payouts.prepare_and_submit(
        {"destination_id": destination["id"], "amount": "250.00"},
        MERCHANT_KEY,
        destination=destination,
        decimals=6,  # from your own records
    )
except PayoutSubmitError as err:
    payout = client.payouts.get(err.payout_id)  # signed: it may be on its way
```

Preparing another payout after a `PayoutSubmitError` can pay twice. A destination must be confirmed with a proof transfer first ([example](examples/06_payouts.py)).

### Dispute reasons

`DISPUTE_OPEN_REASONS` and `DISPUTE_CLOSE_REASONS` list the codes to send. `lookup_dispute_reason(value, "open")` turns a code or its on-chain bytes32 into its description.

### Stablecoins

`stablecoins`, `chain_info`, `eip3009_tokens` and `eip2612_tokens` are a static table of addresses. What the gateway accepts is `client.tokens.list(active=True)`.

## Development

```bash
pip install -e ".[dev]"
pytest
ruff check . && ruff format --check .
mypy rail0 tests
```

`rail0/resources/types.py` and `rail0/dispute_reasons.py` are generated from the gateway's OpenAPI:

```bash
RAIL0_SCHEMA_PATH=/path/to/openapi.json python gen/generate.py
```

Use the spec of a released gateway. By default it reads `../rail0-gateway/docs/openapi.json`.

`tests/fixtures/ts_sdk_vectors.json` holds signatures made by the TypeScript SDK: the tests check that this one produces the same bytes.

## Releasing

A release is an approved pull request: merging it is what publishes. The flow is the one of the other rail0 SDKs.

1. Change pull requests target `release/milestone`, a branch cut from `main`, and are merged into it by the developer. One pull request, `release/milestone` into `main`, carries the release. It is merged with a merge commit, and `release/milestone` is never deleted.
2. Write a summary at the top of that pull request: what the release brings and what does not change. Then run `bin/release-prepare` on `release/milestone`, clean and pushed. It computes the version from the titles merged since the last tag (a breaking change is a major, `feat` a minor, anything else a patch), bumps `pyproject.toml`, and writes the title and the release notes. `bin/release-prepare minor` or `X.Y.Z` sets the version by hand, and `--dry-run` writes nothing.
3. Ask for the review **after** that commit: the approval must be on the final commit, from someone who neither opened the pull request nor wrote any of its changes.
4. On merge, [`release.yml`](.github/workflows/release.yml) checks the approval, runs the CI on the release commit, publishes to PyPI through Trusted Publishing (no API token exists), then creates the tag `vX.Y.Z`, the GitHub release and the Slack message.

The `New release version` check stays red on a pull request into `main` until it carries a new version. A merge that does not change the version releases nothing. If a run stops halfway, Actions → release → Run workflow, on `main`, resumes it: what is already published or tagged is skipped.

The first release is made the same way. Its version must be greater than 0.1.0, which was never published.

One-time settings (repository admins):

- environment `release`, deployment limited to `main`;
- on pypi.org, a pending trusted publisher for the project `rail0`: owner `commercelayer`, repository `rail0-py`, workflow `release.yml`, environment `release`. It creates the project at the first release, and does not reserve the name before it;
- a tag ruleset on `v*`: block updates and deletions, restrict creation to GitHub Actions and admins;
- branch protection on `main`: a required review and the `check` job;
- the secret `PIPELINE_SLACK_CHANNEL_WEBHOOK_URL`. Without it the release goes through and no message is posted.

## License

MIT

"""A self-hosted decision model that speaks TypeSafe's Jev API.

Spike, 2026-12-07: Laya, the open-weights decision model (Convai Innovations,
ModernBERT encoder, 421M English / 322M multilingual), is served by
``laya-serve`` and the ``two-workspaces/laya`` Railway template behind a
Jev-COMPATIBLE API, per its README:

- ``POST /v1/systemone`` and ``GET /v1/models`` "take and return the same
  shapes as api.typesafe.ai", so the TypeSafe SDKs work by setting
  ``TYPESAFE_BASE_URL`` and ``TYPESAFE_API_KEY``;
- auth is ``Authorization: Bearer $LAYA_API_KEY``;
- models are ``laya-auto``, ``laya-english`` and ``laya-multilingual``, and
  TypeSafe names such as ``jev-latest`` map to ``laya-auto``;
- ``usage.output_tokens`` is always 0, as with Jev; input beyond 512 tokens
  (English) or 1024 (multilingual) is truncated, not rejected;
- each answer also carries a ``routing`` field (which checkpoint answered),
  which this adapter ignores.

Because Laya is Jev-compatible, this is `TypeSafeAdapter` with a required
base URL (e.g. ``http://laya.internal:8080``), registered as
``decision_compatible`` with the alias ``laya``. UNVERIFIED: only the README
was read, not Laya's own OpenAPI document; the live check is Task 7.

Its locality comes from the model config, not from this provider, and
defaults to ``cloud``. A model is local only when an admin marks it so AND,
on every call, its endpoint is one the platform operator approved
(OC8_DECISION_LOCAL_ENDPOINTS) and resolves only to loopback or private
addresses (the router's guard). The registry caps its context at 2000
characters for Laya's 512-token input."""

from __future__ import annotations

import httpx

from oc8.modelrouter.decision_adapters.typesafe import TypeSafeAdapter


class CompatibleDecisionAdapter(TypeSafeAdapter):
    provider = "decision_compatible"

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not base_url or not base_url.strip():
            raise ValueError("a Jev-compatible decision provider needs a base URL")
        super().__init__(api_key=api_key, base_url=base_url.strip(), transport=transport)

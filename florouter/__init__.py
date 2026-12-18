"""FloRouter: the FloLabs AI router.

A thin service that sits in front of a LiteLLM proxy. For each OpenAI-style chat
request it applies hard rules, labels the task, looks up the cheapest model that
passes FloBrain's quality bar, forwards the request and writes one decision record.

Requirement IDs in docstrings (FR-n, NFR-n) refer to "SRS: FloRouter, the FloLabs
AI router" (14 Nov 2026).
"""

__version__ = "1.0.0"

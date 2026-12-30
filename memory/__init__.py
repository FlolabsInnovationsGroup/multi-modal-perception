"""Memory logic for FloBrain.

Seat M4: extraction, ranking, chat history, capture and imports. Text comes in with a call and results
go back; nothing is stored. The routes are in ``api/memory_routes.py``.

Seat M2: ``access``, ``records`` and ``search`` (who may see what, list, export, delete, find). This service
does not call them: they are for the FloBrain backend, which has the users and the database. See
``docs/memory/access-and-search.md``.
"""

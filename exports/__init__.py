"""Data export.

`builder.py` is the one place that decides what an export contains; both the
synchronous `GET /account/export` and the durable `POST /exports` go through
it, so there is a single answer to "what may this person take with them".
"""

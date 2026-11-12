"""Document format profiles: how a document must be presented, served as data.

The resolver and the profile shape live in `Backend/drafting/docmodel/`. This
package is only the HTTP surface, and it exists under its own prefix rather than
under `/drafting` for a specific reason: a matter's drafting screens may not name
a `/drafting/…` or a bare `GET /artifacts` route — `contract-check.mjs` and
`casespace-work-check.mjs` both assert it — and they need the page geometry
before a draft exists, on the New draft screen. A neutral prefix is what lets one
copy of this serve the studio and a matter alike.
"""

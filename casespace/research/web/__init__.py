"""Web research for a matter: a seam, switched off.

No web search provider ships with this code, and none is configured by
default. Until one is, every research response says the web was not searched
and why (`coverage.py`), and `service.search` answers the same way. Nothing is
simulated: there is no built-in provider that returns made-up pages.

What is here is everything around a provider, so that connecting one cannot
quietly weaken anything:

* `provider.py`  the interface a provider implements, the registry, and
  `status()`, which says whether one is configured and usable;
* `sanitize.py`  the only path by which words leave for a provider: a short,
  generic legal query with the matter's names, numbers and identifiers taken
  out, or a refusal;
* `service.py`   the search itself: who may, when it is refused, how a
  provider's failure is reported, how each result is classified
  (official source, commentary, news, public discussion) and how the text of a
  retrieved page is treated as material, never as instructions.

**What may leave:** the sanitised query, and nothing else. No document, no
passage, no recorded detail, no party name, no case number, and no prompt.
"""

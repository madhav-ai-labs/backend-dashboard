"""Cross-cutting security controls that belong to no single feature.

    request_context   the id that ties one request's logs, audit rows and error together
    middleware        response headers, the Origin check, anonymous rate limits
    errors            what an unexpected failure is allowed to say to a client
    filetype          what an uploaded file actually is, whatever it claims to be
    logging           keeping secrets and case content out of the logs

Authorization is not here: `authz/` decides who may do what. These are the
controls that hold whoever is asking.
"""

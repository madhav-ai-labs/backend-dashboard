"""Authentication: request identity, sessions, credentials and TOTP.

The seam is `context.get_current_context()`. Every service already called
`get_dev_context()` for "who is asking"; they now call this instead, and it
returns the authenticated user when there is one and falls back to the dev
singleton while AUTH_DISABLED is set. No service signature changed.
"""

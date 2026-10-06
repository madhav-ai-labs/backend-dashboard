"""Published notices (terms, privacy) and the record of who accepted which version.

The text is not written here. `Backend/compliance/policies/` holds one file per
document; a file is shown, and can be accepted, only once it is marked
`published: true` and has a version and a body. Until then every route in this
package answers as if there were nothing to show, so the feature is inert until
counsel's text is added.
"""

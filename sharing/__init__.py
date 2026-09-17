"""External resource sharing.

    service.py          owner side: create, list, revoke, reduce; platform: extend, settings
    external.py         recipient side: open link, verify, view, download, comment
    router.py           /shares and /platform routes
    external_router.py  /external routes (their own cookie; never an internal session)
"""

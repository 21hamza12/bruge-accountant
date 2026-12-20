"""The product's name as users see it, in one place.

Change ``PRODUCT_NAME`` here to rename the product on every screen (page titles, the signed-out
card, the top bar). Two static files cannot read it and must follow by hand, which a test checks:
``app/web/static/manifest.webmanifest`` (``name`` and ``short_name``) and the cache name in
``app/web/sw.js``. This is the product, not the pilot agency: database roles, environment
variables, the agency's own name and the parsing rules for direct sales keep theirs.
"""

from __future__ import annotations

from typing import Final

PRODUCT_NAME: Final = "LYAM"

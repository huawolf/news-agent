"""Select display text from the bilingual GitHub Trending cache."""
from __future__ import annotations

from typing import Any, Dict, Optional


def localize_github_item(
    item: Dict[str, Any],
    locale: str,
    main_locale: str,
    *,
    legacy_translation: Optional[Any] = None,
) -> Dict[str, Any]:
    """Overlay the requested locale without another model or queue lookup."""
    if not locale or locale == main_locale:
        return dict(item)

    legacy_name = getattr(legacy_translation, "name", "") if legacy_translation else ""
    legacy_summary = (
        getattr(legacy_translation, "description", "") if legacy_translation else ""
    )
    name = (
        str(item.get(f"name_{locale}") or "").strip()
        or str(legacy_name or "").strip()
        or str(item.get("name") or item.get("full_name") or "").strip()
    )
    summary = (
        str(item.get(f"summary_{locale}") or "").strip()
        or str(legacy_summary or "").strip()
        or str(item.get("summary") or item.get("description") or "").strip()
    )
    return {**item, "name": name, "summary": summary}

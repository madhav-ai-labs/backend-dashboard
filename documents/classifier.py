from __future__ import annotations


def classify_document(filename: str, text: str) -> str:
    value = f"{filename}\n{text[:2000]}".lower()
    if "first information report" in value or "fir" in value:
        return "fir"
    if "charge sheet" in value or "chargesheet" in value:
        return "charge_sheet"
    if "affidavit" in value:
        return "affidavit"
    if "agreement" in value or "contract" in value:
        return "contract"
    if "petition" in value or "writ" in value:
        return "petition"
    if "order" in value or "judgment" in value:
        return "court_order"
    if "notice" in value:
        return "notice"
    return "document"

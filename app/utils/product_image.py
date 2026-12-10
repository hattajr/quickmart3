"""One rule for the picture a shop product shows."""

from app.config import PRODUCT_IMAGE_BASE_URL


def resolve_product_image(image_url: str | None, barcode: str | None, base_url: str = PRODUCT_IMAGE_BASE_URL) -> str:
    """Return the stored image URL, else the barcode .png under the image base, else "" for none."""
    stored = (image_url or "").strip()
    if stored:
        return stored
    code = (barcode or "").strip()
    if code and base_url:
        return f"{base_url}/{code}.png"
    return ""

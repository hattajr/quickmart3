"""Render checks for the Payment & Contact modal."""

from jinja2 import Environment, FileSystemLoader

TEMPLATES = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)

FULL_CONTEXT = {
    "payment_bank_name": "MG 새마을금고",
    "payment_bank_subtitle": "MG Bank · KFCC",
    "payment_bank_logo": "/static/images/banks/kfcc.svg",
    "payment_account_name": "서울이슬람교육센터",
    "payment_account_name_subtitle": "Center of Islamic Studies Seoul",
    "payment_account_number": "9002-2077-9179-5",
    "payment_contact_phone": "010 3854 6810",
}


def render(context: dict[str, str]) -> str:
    """Render the modal with the given payment context."""
    return TEMPLATES.get_template("home/about.html").render(**context)


def test_full_details_show_bank_copy_button_and_one_phone() -> None:
    html = render(FULL_CONTEXT)
    assert "/static/images/banks/kfcc.svg" in html
    assert "MG Bank · KFCC" in html
    assert "Center of Islamic Studies Seoul" in html
    assert 'data-number="9002-2077-9179-5"' in html
    assert 'aria-label="Copy account number"' in html
    assert 'href="tel:01038546810"' in html
    assert "Have any questions?" in html
    assert "not configured" not in html


def test_missing_optional_fields_fall_back_and_empty_config_says_so() -> None:
    minimal = {key: "" for key in FULL_CONTEXT} | {
        "payment_bank_name": "HANA Bank",
        "payment_account_name": "A",
        "payment_account_number": "1",
    }
    html = render(minimal)
    assert "<img" not in html
    assert "account_balance" in html
    assert "Have any questions?" not in html

    empty = render({key: "" for key in FULL_CONTEXT})
    assert "Payment and contact details are not configured." in empty
    assert "Copy account number" not in empty

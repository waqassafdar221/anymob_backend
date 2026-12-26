import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import EmailStr, Field, model_validator

from anymob.defaults import DEFAULTS, EVENTS, PERMISSIONS, ROLES
from anymob.schemas import MAX_AD_IMAGES, Input, Money, Name, Rate


class General(Input):
    site_name: Name
    tagline: str = Field(max_length=200)
    logo: str = Field(max_length=1000)
    favicon: str = Field(max_length=1000)
    contact_email: EmailStr
    support_phone: str = Field(max_length=30)
    default_city: Name
    currency_format: Literal["symbol", "code", "compact"]


class Section(Input):
    id: Literal["popular_brands", "featured_phones", "featured_shops", "top_deals", "trust_strip"]
    enabled: bool


class Badge(Input):
    title: Name
    description: str = Field(max_length=250)


class HeroSlide(Input):
    id: str = Field(min_length=1, max_length=80)
    image: str = Field(max_length=1000)
    mobile_image: str = Field(default="", max_length=1000)
    alt: str = Field(max_length=200)
    href: str = Field(default="", max_length=500)
    enabled: bool = True

    @model_validator(mode="after")
    def valid_slide(self):
        for image in (self.image, self.mobile_image):
            if image and not (
                re.fullmatch(r"/api/v1/media/[a-zA-Z0-9-]+", image)
                or (re.fullmatch(r"/images/[a-zA-Z0-9_ /.-]+\.(png|jpe?g|webp)", image) and ".." not in image)
            ):
                raise ValueError("Use an uploaded image or a local catalog image")
        if self.href and (not self.href.startswith("/") or self.href.startswith("//") or re.search(r"[\\\s\x00-\x1f\x7f]", self.href)):
            raise ValueError("Slide links must be local page paths")
        if self.enabled and (not self.image or not self.alt.strip()):
            raise ValueError("Enabled slides require an image and descriptive alt text")
        return self


class Homepage(Input):
    slides: list[HeroSlide] = Field(default_factory=lambda: [HeroSlide.model_validate(s) for s in DEFAULTS["homepage"]["slides"]], max_length=4)
    slider_autoplay: bool = True
    slider_interval: int = Field(default=6, ge=3, le=15)
    hero_title: Name
    hero_subtitle: Name
    hero_description: str = Field(max_length=600)
    trust_badges: list[Name] = Field(min_length=3, max_length=3)
    trust_strip: list[Badge] = Field(max_length=4)
    featured_product_count: int = Field(ge=0, le=50)
    featured_store_count: int = Field(ge=0, le=30)
    pinned_store_ids: list[str] = Field(max_length=30)
    pinned_product_ids: list[str] = Field(max_length=50)
    sections: list[Section] = Field(min_length=5, max_length=5)

    @model_validator(mode="after")
    def ordered_sections(self):
        if len({slide.id for slide in self.slides}) != len(self.slides):
            raise ValueError("Slide IDs must be unique")
        if len({s.id for s in self.sections}) != 5:
            raise ValueError("Include each homepage section once")
        if len(set(self.pinned_store_ids)) != len(self.pinned_store_ids) or len(
            set(self.pinned_product_ids)
        ) != len(self.pinned_product_ids):
            raise ValueError("Pins must be unique")
        if (
            len(self.pinned_store_ids) > self.featured_store_count
            or len(self.pinned_product_ids) > self.featured_product_count
        ):
            raise ValueError("Featured counts must accommodate pins")
        return self


class Courier(Input):
    name: Literal["TCS", "Leopards", "M&P", "Trax"]
    enabled: bool


class Commerce(Input):
    payment_methods: list[Literal["cod", "bank_transfer", "card", "jazzcash", "easypaisa"]] = Field(
        min_length=1, max_length=5
    )
    cod_maximum: Money
    minimum_order: Money
    auto_cancel_hours: int = Field(ge=1, le=720)
    auto_complete_days: int = Field(ge=1, le=90)
    return_window_days: int = Field(ge=0, le=365)
    dispute_escalation_hours: int = Field(ge=1, le=720)
    payout_schedule: Literal["weekly", "on_request"]
    minimum_payout: Money
    holding_period_days: int = Field(ge=0, le=365)
    couriers: list[Courier] = Field(min_length=4, max_length=4)
    maximum_delivery_fee: Money

    @model_validator(mode="after")
    def limits(self):
        if self.holding_period_days < self.return_window_days or self.minimum_payout <= 0:
            raise ValueError("Holding period must cover returns; payout minimum must be positive")
        if len({c.name for c in self.couriers}) != 4 or len(set(self.payment_methods)) != len(
            self.payment_methods
        ):
            raise ValueError("Duplicate couriers or payment methods")
        if "cod" in self.payment_methods and self.cod_maximum < self.minimum_order:
            raise ValueError("COD maximum is below the minimum order")
        return self


class Catalog(Input):
    auto_approve_verified_products: bool
    auto_approve_ads: bool
    review_under_days: int = Field(ge=0, le=365)
    ad_expiry_days: int = Field(ge=1, le=365)
    max_product_images: int = Field(ge=1, le=20)
    max_ad_images: int = Field(ge=1, le=MAX_AD_IMAGES)
    banned_words: list[Name] = Field(max_length=100)
    price_warning_percent: int = Field(ge=1, le=99)


VARIABLES = {
    "site_name",
    "customer_name",
    "store_name",
    "order_number",
    "tracking_number",
    "pickup_code",
    "amount",
    "payout_id",
    "reference",
    "reason",
    "product_name",
    "reset_link",
    "code",
    "expires_minutes",
}


def validate_template(value):
    if any(key not in VARIABLES for key in re.findall(r"\{\{\s*([a-z_]+)\s*\}\}", value)):
        raise ValueError("Unknown template variable")
    if re.search(r"[{}]", re.sub(r"\{\{\s*[a-z_]+\s*\}\}", "", value)):
        raise ValueError("Variables must use {{variable_name}} syntax")


class Template(Input):
    email_subject: str = Field(min_length=1, max_length=300)
    email_body: str = Field(min_length=1, max_length=8000)
    sms: str = Field(min_length=1, max_length=1600)

    @model_validator(mode="after")
    def templates(self):
        for value in [self.email_subject, self.email_body, self.sms]:
            validate_template(value)
        return self


class Notifications(Input):
    templates: dict[str, Template]
    otp_sms: str = Field(min_length=1, max_length=1600)

    @model_validator(mode="after")
    def complete(self):
        if set(self.templates) != set(EVENTS):
            raise ValueError("Include every notification event")
        validate_template(self.otp_sms)
        if not re.search(r"\{\{\s*code\s*\}\}", self.otp_sms):
            raise ValueError("OTP text must contain the code variable")
        return self


class Team(Input):
    permissions: dict[str, dict[str, bool]]

    @model_validator(mode="after")
    def permissions_valid(self):
        if set(self.permissions) != set(ROLES) or any(
            set(v) != set(PERMISSIONS) for v in self.permissions.values()
        ):
            raise ValueError("Include all roles and permissions")
        if not all(self.permissions["super_admin"].values()):
            raise ValueError("Super Admin retains every permission")
        return self


class Maintenance(Input):
    enabled: bool
    message: str = Field(max_length=600)

    @model_validator(mode="after")
    def required_message(self):
        if self.enabled and not self.message:
            raise ValueError("Maintenance message is required")
        return self


LOCAL_IMAGE = r"/api/v1/media/[a-zA-Z0-9-]+"
CATALOG_IMAGE = r"/images/[a-zA-Z0-9_ /.-]+\.(png|jpe?g|webp)"


def local_link(href: str) -> bool:
    return href.startswith("/") and not href.startswith("//") and not re.search(r"[\\\s\x00-\x1f\x7f]", href)


def web_link(href: str) -> bool:
    """A page on this site, or a full http(s) address elsewhere: no credentials, spaces or control characters."""
    if local_link(href):
        return True
    if re.search(r"[\\\s\x00-\x1f\x7f]", href) or not re.match(r"https?://", href, re.I):
        return False
    try:
        parts = urlsplit(href)
        return bool(parts.hostname) and "@" not in parts.netloc
    except ValueError:
        return False


class Popup(Input):
    """A promotional popup on the public site: one shows per visit, the first eligible in list order."""

    id: str = Field(min_length=1, max_length=80)
    enabled: bool = False
    title: str = Field(default="", max_length=120)
    message: str = Field(default="", max_length=500)
    image: str = Field(default="", max_length=1000)
    # A coupon from Admin → Plans & Commission; the popup hides while it is not redeemable.
    coupon_code: str = Field(default="", max_length=40)
    button_label: str = Field(default="", max_length=40)
    button_href: str = Field(default="", max_length=500)
    # Inclusive Pakistan-time dates; blank means no limit.
    start_date: str = Field(default="", max_length=10)
    end_date: str = Field(default="", max_length=10)
    pages: Literal["all", "home"] = "all"
    audience: Literal["everyone", "guests"] = "everyone"
    frequency: Literal["once", "daily", "session"] = "once"
    delay_seconds: int = Field(default=3, ge=0, le=60)

    @model_validator(mode="after")
    def valid_popup(self):
        from datetime import date

        if self.image and not (
            re.fullmatch(LOCAL_IMAGE, self.image)
            or (re.fullmatch(CATALOG_IMAGE, self.image) and ".." not in self.image)
        ):
            raise ValueError("Use an uploaded image for the popup")
        self.coupon_code = self.coupon_code.upper()
        if self.coupon_code and not re.fullmatch(r"[A-Z0-9_-]{2,40}", self.coupon_code):
            raise ValueError("Coupon codes use 2–40 letters, numbers, hyphens or underscores")
        if bool(self.button_label) != bool(self.button_href):
            raise ValueError("A popup button needs both a label and a link")
        if self.button_href and not web_link(self.button_href):
            raise ValueError(
                "The button link must be a page on this site, such as /deals, or a full web address starting with https://"
            )
        for value in (self.start_date, self.end_date):
            if value:
                try:
                    date.fromisoformat(value)
                except ValueError:
                    raise ValueError("Popup dates must use YYYY-MM-DD") from None
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError("A popup cannot end before it starts")
        if self.enabled and not self.title:
            raise ValueError("Enabled popups need a title")
        return self


class Popups(Input):
    items: list[Popup] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def unique_ids(self):
        if len({popup.id for popup in self.items}) != len(self.items):
            raise ValueError("Popup IDs must be unique")
        return self


class Revenue(Input):
    default_commission: Rate


SETTINGS = {
    "general": General,
    "homepage": Homepage,
    "commerce": Commerce,
    "catalog": Catalog,
    "notifications": Notifications,
    "team": Team,
    "maintenance": Maintenance,
    "revenue": Revenue,
    "popups": Popups,
}

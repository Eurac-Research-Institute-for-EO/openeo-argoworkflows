import base64
import datetime
import hashlib
import hmac
import logging
import time
import uuid
from urllib import parse
from uuid import UUID

from fastapi import Header, HTTPException, Request
from openeo_argoworkflows_api.settings import ExtendedAppSettings
from openeo_fastapi.client.auth import Authenticator, IssuerHandler, User
from openeo_fastapi.client.psql import engine
from pydantic import BaseModel, ValidationError, field_validator

logger = logging.getLogger("")


# Signed url Classes
#
# Signed URLs let a user hand out a time-limited link to one of their result
# files. The signing key is ALWAYS the server-side OPENEO_SIGN_KEY: the
# KeyName in the URL is only checked, never used to look up a key (#197).
SIGN_KEY_NAME = "OPENEO_SIGN_KEY"


class SignedQuery(BaseModel):
    Expires: int
    KeyName: str
    UserId: UUID
    Signature: str


class SignedUrl(BaseModel):
    path: str
    query: SignedQuery

    @field_validator("query", mode="before")
    @classmethod
    def query_to_dict(cls, v):
        if isinstance(v, str):
            return dict(parse.parse_qsl(v, keep_blank_values=True))
        return v


def _signing_key() -> bytes:
    """Return the server-side signing key, decoded.

    Raises RuntimeError if OPENEO_SIGN_KEY is missing or not valid base64, so a
    misconfigured deployment fails loudly instead of signing with a guessable key.
    """
    settings = ExtendedAppSettings()
    raw = settings.OPENEO_SIGN_KEY
    if not raw:
        raise RuntimeError("OPENEO_SIGN_KEY is not set; signed URLs are disabled.")
    try:
        key = base64.urlsafe_b64decode(str(raw))
    except Exception as exc:  # binascii.Error, ValueError
        raise RuntimeError("OPENEO_SIGN_KEY is not valid urlsafe base64.") from exc
    if len(key) < 16:
        raise RuntimeError("OPENEO_SIGN_KEY must decode to at least 16 bytes.")
    return key


def _signature(key: bytes, url_to_sign: str) -> str:
    digest = hmac.new(key, url_to_sign.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("utf-8").rstrip("=")


def validate_authorization(authorization: str = Header()):
    settings = ExtendedAppSettings()
    issuer = IssuerHandler(
        issuer_uri=settings.OIDC_URL,
        policies=list(settings.OIDC_POLICIES or []),
    )

    user_info = issuer.validate_token(authorization)
    found_user = engine.get_first_or_default(
        User, engine.Filter(column_name="oidc_sub", value=user_info["sub"])
    )
    if found_user:
        return found_user

    user = User(user_id=uuid.uuid4(), oidc_sub=user_info["sub"])
    engine.create(create_object=user)
    return user


class ExtendedAuthenticator(Authenticator):
    @classmethod
    def validate(cls, authorization: str = Header()):
        return validate_authorization(authorization)

    @classmethod
    async def signed_url_or_validate(cls, request: Request):
        if "Authorization" not in request.headers:
            # See if it's a signed url
            if cls.verify_signed_url(request.url.__str__()):
                user = await cls.validate_signed_url(request)
                return user
            else:
                raise HTTPException(
                    status_code=401,
                    detail="Can't authorize. Neither Authorization header, or signed url have been provided.",
                )
        user = cls.validate(request.headers.get("Authorization"))
        return user

    @classmethod
    def sign_url(cls, url, key_name: str, user_id: str, expiration_time):
        """Return `url` with Expires, KeyName, UserId and Signature appended.

        Args:
            url: URL (path) to sign.
            key_name: must be "OPENEO_SIGN_KEY"; kept for backwards compatibility.
            user_id: the user the link grants access as.
            expiration_time: a datetime (naive = local time) or a unix timestamp.
        """
        if key_name != SIGN_KEY_NAME:
            raise ValueError(f"Unsupported signing key name: {key_name!r}")

        if isinstance(expiration_time, datetime.datetime):
            expiration_timestamp = int(expiration_time.timestamp())
        else:
            expiration_timestamp = int(expiration_time)

        stripped_url = url.strip()
        parsed_url = parse.urlsplit(stripped_url)
        separator = "&" if parsed_url.query else "?"

        url_to_sign = (
            f"{stripped_url}{separator}Expires={expiration_timestamp}"
            f"&KeyName={SIGN_KEY_NAME}&UserId={user_id}"
        )
        signature = _signature(_signing_key(), url_to_sign)
        return f"{url_to_sign}&Signature={signature}"

    @classmethod
    def verify_signed_url(cls, url: str):
        """Check that the URL carries the signed-URL query parameters."""
        try:
            SignedUrl(path=url.split("?")[0], query=url.split("?")[1])
        except (ValidationError, IndexError):
            raise HTTPException(
                status_code=401, detail="Signed URL could not be parsed."
            )
        return True

    @classmethod
    async def validate_signed_url(cls, request: Request):
        """Return the user a signed URL grants access as, or raise 401."""
        unauthorized = HTTPException(status_code=401, detail="Signed URL not valid.")

        path = request.url.path
        raw_query = request.url.query
        marker = "&Signature="
        if marker not in raw_query:
            raise unauthorized
        signed_part, given_signature = raw_query.rsplit(marker, 1)

        try:
            signed_url = SignedUrl(path=path, query=raw_query)
        except ValidationError:
            raise unauthorized

        # The key is never chosen by the caller (#197).
        if signed_url.query.KeyName != SIGN_KEY_NAME:
            raise unauthorized

        if signed_url.query.Expires < int(time.time()):
            raise HTTPException(status_code=401, detail="Signed URL has expired.")

        try:
            key = _signing_key()
        except RuntimeError:
            logger.error("Signed URL rejected: OPENEO_SIGN_KEY is not configured.")
            raise unauthorized

        expected = _signature(key, f"{path}?{signed_part}")
        if not hmac.compare_digest(expected, parse.unquote(given_signature)):
            raise unauthorized

        user = engine.get(get_model=User, primary_key=signed_url.query.UserId)
        if not user:
            raise unauthorized
        return user


# Make Depends(Authenticator.validate) in inherited upstream routes (e.g.
# JobsRegister.list_jobs) resolve to our argo-specific validation.
Authenticator.validate = ExtendedAuthenticator.validate


# TODO Move upstream to openeo fastapi
from enum import Enum
from typing import List, Optional

from fastapi import Response
from openeo_fastapi.api.types import Link
from pydantic import AnyUrl, BaseModel, Field


class GrantType(Enum):
    implicit = "implicit"
    authorization_code_pkce = "authorization_code+pkce"
    urn_ietf_params_oauth_grant_type_device_code_pkce = (
        "urn:ietf:params:oauth:grant-type:device_code+pkce"
    )
    refresh_token = "refresh_token"


class DefaultClient(BaseModel):
    id: str = Field(
        ...,
        description="The OpenID Connect Client ID to be used in the authentication procedure.",
    )
    grant_types: list[GrantType] = Field(
        ...,
        description="List of authorization grant types (flows) supported by the OpenID Connect client.\nA grant type descriptor consist of a OAuth 2.0 grant type,\nwith an additional `+pkce` suffix when the grant type should be used with\nthe PKCE extension as defined in [RFC 7636](https://www.rfc-editor.org/rfc/rfc7636.html).\n\nAllowed values:\n- `implicit`: Implicit Grant as specified in [RFC 6749, sec. 1.3.2](https://www.rfc-editor.org/rfc/rfc6749.html#section-1.3.2)\n- `authorization_code+pkce`: Authorization Code Grant as specified in [RFC 6749, sec. 1.3.1](https://www.rfc-editor.org/rfc/rfc6749.html#section-1.3.1), with PKCE extension.\n- `urn:ietf:params:oauth:grant-type:device_code+pkce`: Device Authorization Grant (aka Device Code Flow) as specified in [RFC 8628](https://www.rfc-editor.org/rfc/rfc8628.html), with PKCE extension. Note that the combination of this grant with the PKCE extension is *not standardized* yet.\n- `refresh_token`: Refresh Token as specified in [RFC 6749, sec. 1.5](https://www.rfc-editor.org/rfc/rfc6749.html#section-1.5)",
    )
    redirect_urls: Optional[list[AnyUrl]] = Field(
        None,
        description="List of redirect URLs that are whitelisted by the OpenID Connect client.\nRedirect URLs MUST be provided when the OpenID Connect client supports\nthe `implicit` or `authorization_code+pkce` authorization flows.",
    )


class Provider(BaseModel):
    id: str = Field(
        ...,
        pattern=r"[\d\w]{1,20}",
        description="A **unique** identifier for the OpenID Connect Provider to be as prefix for the Bearer token.",
    )
    issuer: AnyUrl = Field(
        ...,
        description="The [issuer location](https://openid.net/specs/openid-connect-discovery-1_0.html#ProviderConfig) (also referred to as 'authority' in some client libraries) is the URL of the OpenID Connect provider, which conforms to a set of rules:\n1. After appending `/.well-known/openid-configuration` to the URL, a [HTTP/1.1 GET request](https://openid.net/specs/openid-connect-discovery-1_0.html#ProviderConfigurationRequest) to the concatenated URL MUST return a [OpenID Connect Discovery Configuration Response](https://openid.net/specs/openid-connect-discovery-1_0.html#ProviderConfigurationResponse). The response provides all information required to authenticate using OpenID Connect.\n2. The URL MUST NOT contain a terminating forward slash `/`.",
        examples=["https://accounts.google.com"],
    )
    scopes: Optional[list[str]] = Field(
        None,
        description="A list of OpenID Connect scopes that the client MUST include when requesting authorization. If scopes are specified, the list MUST at least contain the `openid` scope.",
    )
    title: str = Field(
        ...,
        description="The name that is publicly shown in clients for this OpenID Connect provider.",
    )
    description: Optional[str] = Field(
        None,
        description="A description that explains how the authentication procedure works.\n\nIt should make clear how to register and get credentials. This should\ninclude instruction on setting up `client_id`, `client_secret` and `redirect_uri`.\n\n[CommonMark 0.29](http://commonmark.org/) syntax MAY be used for rich\ntext representation.",
    )
    default_clients: Optional[list[DefaultClient]] = Field(
        None,
        description='List of default OpenID Connect clients that can be used by an openEO client\nfor OpenID Connect based authentication.\n\nA default OpenID Connect client is managed by the backend implementer.\nIt MUST be configured to be usable without a client secret,\nwhich limits its applicability to OpenID Connect grant types like\n"Authorization Code Grant with PKCE" and "Device Authorization Grant with PKCE"\n\nA default OpenID Connect client is provided without availability guarantees.\nThe backend implementer CAN revoke, reset or update it any time.\nAs such, openEO clients SHOULD NOT store or cache default OpenID Connect client information\nfor long term usage.\nA default OpenID Connect client is intended to simplify authentication for novice users.\nFor production use cases, it is RECOMMENDED to set up a dedicated OpenID Connect client.',
        title="Default OpenID Connect Clients",
    )
    links: Optional[list[Link]] = Field(
        None,
        description="Links related to this provider, for example a\nhelp page or a page to register a new user account.\n\nFor relation types see the lists of\n[common relation types in openEO](#section/API-Principles/Web-Linking).",
    )


class CredentialsOidcGetResponse(BaseModel):
    providers: list[Provider] = Field(
        ...,
        description="The first provider in this list is the default provider for authentication. Clients can either pre-select or directly use the default provider for authentication if the user doesn't specify a specific value.",
    )


def get_credentials_oidc() -> Response:
    """
    OpenID Connect authentication.
    """

    settings = ExtendedAppSettings()

    return CredentialsOidcGetResponse(
        providers=[
            Provider(
                id=settings.OIDC_ORGANISATION,
                title="Eurac Keycloak",
                issuer=settings.OIDC_URL,
                scopes=[
                    "openid",
                    "email",
                    "eduperson_entitlement",
                    "eduperson_scoped_affiliation",
                ],
                default_clients=[
                    DefaultClient(
                        id="openeo-platform-default-client",
                        redirect_urls=[
                            "https://editor.openeo.cloud",
                            "https://editor.openeo.org",
                            "http://localhost:1410/",
                            "https://openeo.eurac.edu/editor/",
                            "https://dev.openeo.eurac.edu/editor/",
                        ],
                        grant_types=[
                            GrantType.authorization_code_pkce,
                            GrantType.urn_ietf_params_oauth_grant_type_device_code_pkce,
                            GrantType.refresh_token,
                        ],
                    )
                ],
            )
        ]
    )

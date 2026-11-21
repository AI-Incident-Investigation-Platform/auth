import base64

import pytest
from aiip_kit.errors import NotAuthenticatedError as KitNotAuthenticatedError
from aiip_kit.service_auth.jwks import JwksKeys
from aiip_kit.service_auth.verifier import JwtServiceTokenVerifier
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.db.uow import UnitOfWork
from src.core.security.exc import NotAuthenticatedError
from src.core.security.service import SecurityService
from src.core.service_clients.exc import ClientNotRegisteredError, ClientSecretExistsError
from src.core.service_clients.registry import Grants
from src.core.service_clients.service import ServiceClients
from src.main import container

TOKEN_URL = "/internal/v1/oauth/token"
REGISTRY: dict[str, Grants] = {
    "incidents": {
        "projects": frozenset({"projects.acl.read", "projects.tokens.read"}),
        "ai-backend": frozenset({"ai.investigations.start"}),
    },
    "ingest": {"projects": frozenset({"projects.tokens.read"})},
}


def basic(client_id: str, secret: str) -> dict[str, str]:
    encoded = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    return {"Authorization": f"Basic {encoded}"}


async def request_token(client: AsyncClient, headers: dict[str, str], **form: str) -> Response:
    return await client.post(
        TOKEN_URL, data={"grant_type": "client_credentials", **form}, headers=headers
    )


async def issue(db: AsyncSession, client_id: str, *, rotate: bool = False) -> str:
    return await ServiceClients(UnitOfWork(db)).issue_secret(client_id, REGISTRY, rotate=rotate)


@pytest.mark.case(id="OAUTH-001")
async def test_client_gets_token_accepted_only_by_service_verifier(
    client: AsyncClient, db: AsyncSession
) -> None:
    secret = await issue(db, "incidents")

    response = await request_token(
        client, basic("incidents", secret), audience="projects", scope="projects.acl.read"
    )
    everything = await request_token(client, basic("incidents", secret), audience="projects")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == 300
    assert body["scope"] == "projects.acl.read"
    assert everything.json()["scope"] == "projects.acl.read projects.tokens.read"
    verifier = JwtServiceTokenVerifier(
        JwksKeys(client, "/.well-known/jwks.json"), audience="projects"
    )
    caller = await verifier.verify(f"Bearer {body['access_token']}", "projects.acl.read")
    assert caller.service == "incidents"
    with pytest.raises(KitNotAuthenticatedError):
        await JwtServiceTokenVerifier(
            JwksKeys(client, "/.well-known/jwks.json"), audience="incidents"
        ).verify(f"Bearer {body['access_token']}", "projects.acl.read")
    with pytest.raises(NotAuthenticatedError):
        (await container.get(SecurityService)).decode_access_token(body["access_token"])
    me = await client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"}
    )
    assert me.status_code == 401


@pytest.mark.case(id="OAUTH-002")
async def test_token_is_refused_beyond_client_grants(client: AsyncClient, db: AsyncSession) -> None:
    secret = await issue(db, "ingest")
    headers = basic("ingest", secret)

    foreign_audience = await request_token(client, headers, audience="incidents")
    foreign_scope = await request_token(
        client, headers, audience="projects", scope="projects.acl.read"
    )
    wrong_secret = await request_token(client, basic("ingest", "guess"), audience="projects")
    no_basic = await request_token(client, {}, audience="projects")
    wrong_grant = await client.post(
        TOKEN_URL, data={"grant_type": "password", "audience": "projects"}, headers=headers
    )
    no_audience = await request_token(client, headers)
    await ServiceClients(UnitOfWork(db)).sync({"incidents": REGISTRY["incidents"]})
    disabled = await request_token(client, headers, audience="projects")

    assert foreign_audience.status_code == foreign_scope.status_code == 403
    assert foreign_audience.json()["error"]["code"] == "oauth.audience_forbidden"
    assert foreign_scope.json()["error"]["code"] == "oauth.scope_forbidden"
    assert foreign_scope.json()["error"]["details"] == {"scopes": ["projects.acl.read"]}
    assert wrong_secret.status_code == no_basic.status_code == disabled.status_code == 401
    assert {r.json()["error"]["code"] for r in (wrong_secret, no_basic, disabled)} == {
        "oauth.invalid_client"
    }
    assert wrong_grant.status_code == no_audience.status_code == 422
    assert wrong_grant.json()["error"]["code"] == "oauth.unsupported_grant_type"
    assert no_audience.json()["error"]["code"] == "oauth.audience_missing"


@pytest.mark.case(id="OAUTH-003")
async def test_registry_drives_clients_and_secret_is_issued_once(
    client: AsyncClient, db: AsyncSession
) -> None:
    clients = ServiceClients(UnitOfWork(db))
    first = await issue(db, "ingest")

    with pytest.raises(ClientSecretExistsError):
        await issue(db, "ingest")
    with pytest.raises(ClientNotRegisteredError):
        await issue(db, "stranger")
    rotated = await issue(db, "ingest", rotate=True)
    old = await request_token(client, basic("ingest", first), audience="projects")
    new = await request_token(client, basic("ingest", rotated), audience="projects")
    await clients.sync(REGISTRY)

    assert rotated != first
    assert old.status_code == 401
    assert new.status_code == 200
    stored = await UnitOfWork(db).service_clients.get_by_id("incidents")
    assert stored is not None
    assert stored.enabled is True
    assert stored.secret_digest is None
    assert stored.grants == {
        "projects": ["projects.acl.read", "projects.tokens.read"],
        "ai-backend": ["ai.investigations.start"],
    }

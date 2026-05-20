"""Keycloak integration helpers for auth and admin operations."""

from __future__ import annotations

import os
from typing import Any

import httpx
import jwt


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


class KeycloakClient:
    def __init__(self):
        self.enabled = _as_bool(os.getenv("KEYCLOAK_ENABLED"), default=False)
        self.base_url = os.getenv("KEYCLOAK_URL", "").rstrip("/")
        self.realm = os.getenv("KEYCLOAK_REALM", "master")
        self.client_id = os.getenv("KEYCLOAK_CLIENT_ID", "")
        self.client_secret = os.getenv("KEYCLOAK_CLIENT_SECRET", "")
        self.admin_client_id = os.getenv("KEYCLOAK_ADMIN_CLIENT_ID", self.client_id)
        self.admin_client_secret = os.getenv("KEYCLOAK_ADMIN_CLIENT_SECRET", self.client_secret)
        self.verify_aud = _as_bool(os.getenv("KEYCLOAK_VERIFY_AUDIENCE"), default=False)

        self.issuer = f"{self.base_url}/realms/{self.realm}" if self.base_url else ""
        self.token_url = f"{self.issuer}/protocol/openid-connect/token" if self.issuer else ""
        self.jwks_url = f"{self.issuer}/protocol/openid-connect/certs" if self.issuer else ""
        self.admin_base = f"{self.base_url}/admin/realms/{self.realm}" if self.base_url else ""

        self._jwks_client = jwt.PyJWKClient(self.jwks_url) if (self.enabled and self.jwks_url) else None

    def is_configured(self) -> bool:
        return bool(self.enabled and self.base_url and self.realm and self.client_id)

    def decode_access_token(self, access_token: str) -> dict[str, Any]:
        if not self.is_configured() or not self._jwks_client:
            raise ValueError("Keycloak auth is not configured")
        signing_key = self._jwks_client.get_signing_key_from_jwt(access_token).key
        kwargs: dict[str, Any] = {
            "algorithms": ["RS256"],
            "issuer": self.issuer,
            "options": {"verify_aud": self.verify_aud},
        }
        if self.verify_aud:
            kwargs["audience"] = self.client_id
        return jwt.decode(access_token, signing_key, **kwargs)

    async def password_login(self, username: str, password: str) -> dict[str, Any]:
        if not self.is_configured():
            raise ValueError("Keycloak auth is not configured")

        form = {
            "grant_type": "password",
            "client_id": self.client_id,
            "username": username,
            "password": password,
            "scope": "openid profile email",
        }
        if self.client_secret:
            form["client_secret"] = self.client_secret

        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(self.token_url, data=form)
        if resp.status_code >= 400:
            detail = "invalid_credentials"
            try:
                detail = resp.json().get("error_description") or resp.json().get("error") or detail
            except Exception:
                pass
            raise PermissionError(detail)
        return resp.json()

    async def _get_admin_token(self) -> str:
        if not self.enabled:
            raise ValueError("Keycloak is disabled")
        if not self.admin_client_id:
            raise ValueError("KEYCLOAK_ADMIN_CLIENT_ID is required")

        form = {
            "grant_type": "client_credentials",
            "client_id": self.admin_client_id,
        }
        if self.admin_client_secret:
            form["client_secret"] = self.admin_client_secret

        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(self.token_url, data=form)
        if resp.status_code >= 400:
            raise PermissionError(f"Failed to get Keycloak admin token: {resp.text[:500]}")
        data = resp.json()
        token = data.get("access_token")
        if not token:
            raise PermissionError("Keycloak admin token missing in response")
        return token

    async def _admin_request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | list | None = None,
        params: dict | None = None,
    ) -> httpx.Response:
        token = await self._get_admin_token()
        url = f"{self.admin_base}{path}"
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(timeout=25) as client:
            resp = await client.request(method, url, headers=headers, json=json_body, params=params)
        return resp

    async def create_user(self, email: str, name: str, password: str | None = None, enabled: bool = True) -> str:
        username = email
        first_name, last_name = _split_name(name)
        payload = {
            "username": username,
            "email": email,
            "enabled": enabled,
            "firstName": first_name,
            "lastName": last_name,
            "emailVerified": True,
        }
        resp = await self._admin_request("POST", "/users", json_body=payload)
        if resp.status_code not in (201, 204):
            raise ValueError(f"Keycloak create user failed: {resp.text[:500]}")

        location = resp.headers.get("Location", "")
        user_id = location.rstrip("/").split("/")[-1] if location else ""
        if not user_id:
            user_id = await self.find_user_id_by_email(email)
        if not user_id:
            raise ValueError("Unable to resolve Keycloak user id after create")

        if password:
            await self.set_user_password(user_id, password)
        return user_id

    async def set_user_password(self, user_id: str, password: str, temporary: bool = False):
        payload = {"type": "password", "value": password, "temporary": temporary}
        resp = await self._admin_request("PUT", f"/users/{user_id}/reset-password", json_body=payload)
        if resp.status_code not in (204, 200):
            raise ValueError(f"Keycloak set password failed: {resp.text[:500]}")

    async def find_user_id_by_email(self, email: str) -> str | None:
        resp = await self._admin_request("GET", "/users", params={"email": email, "exact": "true"})
        if resp.status_code >= 400:
            raise ValueError(f"Keycloak user lookup failed: {resp.text[:500]}")
        users = resp.json() or []
        if not users:
            return None
        return users[0].get("id")

    async def get_realm_role(self, role_name: str) -> dict[str, Any]:
        resp = await self._admin_request("GET", f"/roles/{role_name}")
        if resp.status_code >= 400:
            raise ValueError(f"Role '{role_name}' not found in Keycloak realm")
        return resp.json()

    async def set_user_realm_role(self, user_id: str, role_name: str, managed_roles: list[str]):
        current_resp = await self._admin_request("GET", f"/users/{user_id}/role-mappings/realm")
        if current_resp.status_code >= 400:
            raise ValueError(f"Failed to load current role mappings: {current_resp.text[:500]}")
        current_roles = current_resp.json() or []
        to_remove = [r for r in current_roles if r.get("name") in managed_roles]
        if to_remove:
            remove_resp = await self._admin_request(
                "DELETE",
                f"/users/{user_id}/role-mappings/realm",
                json_body=to_remove,
            )
            if remove_resp.status_code not in (204, 200):
                raise ValueError(f"Failed removing prior roles: {remove_resp.text[:500]}")

        role_repr = await self.get_realm_role(role_name)
        add_resp = await self._admin_request(
            "POST",
            f"/users/{user_id}/role-mappings/realm",
            json_body=[role_repr],
        )
        if add_resp.status_code not in (204, 200):
            raise ValueError(f"Failed assigning role '{role_name}': {add_resp.text[:500]}")

    async def disable_user(self, user_id: str):
        resp = await self._admin_request("PUT", f"/users/{user_id}", json_body={"enabled": False})
        if resp.status_code not in (204, 200):
            raise ValueError(f"Failed disabling Keycloak user: {resp.text[:500]}")


def _split_name(name: str) -> tuple[str, str]:
    full = (name or "").strip()
    if not full:
        return "User", ""
    parts = full.split()
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], " ".join(parts[1:])

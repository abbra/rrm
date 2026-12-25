"""Users provisioned by an identity provider, which authenticates with one static bearer token."""

from __future__ import annotations

import hmac
from typing import Any, Callable

from .. import scim
from ..http import ApiError, Request, Status
from .base import Area


class Scim(Area):
    def register(self, r: Callable[..., None]) -> None:
        for method, handler in (("GET", self.scim_list), ("POST", self.scim_create)):
            r(method, r"/scim/v2/Users", handler, role="public")
        for method, handler in (("GET", self.scim_get), ("PUT", self.scim_replace), ("PATCH", self.scim_patch), ("DELETE", self.scim_delete)):
            r(method, r"/scim/v2/Users/([^/]+)", handler, role="public")
        r("GET", r"/scim/v2/ServiceProviderConfig", lambda c: self._scim(c, lambda: scim.service_provider_config()), role="public")

    def _scim(self, c: Request, fn: Any) -> Any:
        supplied = c.headers.get("Authorization", "").removeprefix("Bearer ")
        if not self.app.scim_token:
            raise ApiError(404, "not found")
        if not hmac.compare_digest(supplied.encode(), self.app.scim_token.encode()):
            raise ApiError(401, "SCIM token required")
        try:
            return fn()
        except scim.ScimError as exc:
            raise ApiError(exc.status, exc.detail, exc.scim_type) from None

    @property
    def _base(self) -> str:
        return self.app.public_url

    def scim_list(self, c: Request) -> Any:
        return self._scim(c, lambda: self.app.scim.list(c.query, self._base))

    def scim_create(self, c: Request) -> Any:
        return self._scim(c, lambda: Status(201, self.app.scim.create(c.json(), self._base)))

    def scim_get(self, c: Request, uid: str) -> Any:
        return self._scim(c, lambda: self.app.scim.get(uid, self._base))

    def scim_replace(self, c: Request, uid: str) -> Any:
        return self._scim(c, lambda: self.app.scim.replace(uid, c.json(), self._base))

    def scim_patch(self, c: Request, uid: str) -> Any:
        return self._scim(c, lambda: self.app.scim.patch(uid, c.json(), self._base))

    def scim_delete(self, c: Request, uid: str) -> Any:
        return self._scim(c, lambda: (self.app.scim.delete(uid), Status(204, None))[1])

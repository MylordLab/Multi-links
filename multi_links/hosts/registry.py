"""Registro central de hosts ativos e planejados."""

from __future__ import annotations

from multi_links.hosts.base import BaseHostResolver
from multi_links.hosts.datanodes import DataNodesResolver
from multi_links.hosts.fuckingfast import FuckingFastResolver
from multi_links.hosts.gofile import GofileResolver
from multi_links.hosts.mediafire import MediaFireResolver
from multi_links.hosts.megaup import MegaUpResolver
from multi_links.hosts.pixeldrain import PixeldrainResolver
from multi_links.hosts.rootz import RootzResolver
from multi_links.hosts.transferit import TransferItResolver
from multi_links.models import HostMeta


PLANNED_HOSTS: tuple[HostMeta, ...] = ()


class HostRegistry:
    """Mantém os resolvedores registrados e permite auto-detecção por URL."""

    def __init__(self) -> None:
        self._resolvers: dict[str, BaseHostResolver] = {}
        self.register(MediaFireResolver())
        self.register(FuckingFastResolver())
        self.register(RootzResolver())
        self.register(GofileResolver())
        self.register(TransferItResolver())
        self.register(DataNodesResolver())
        self.register(PixeldrainResolver())
        self.register(MegaUpResolver())

    def register(self, resolver: BaseHostResolver) -> None:
        self._resolvers[resolver.meta.host_id] = resolver

    def get(self, host_id: str) -> BaseHostResolver | None:
        return self._resolvers.get(host_id)

    def active_resolvers(self) -> list[BaseHostResolver]:
        return list(self._resolvers.values())

    def all_host_meta(self) -> list[HostMeta]:
        active = [r.meta for r in self._resolvers.values()]
        return active + list(PLANNED_HOSTS)

    def detect_resolver(self, url: str) -> BaseHostResolver | None:
        for resolver in self._resolvers.values():
            if resolver.matches(url):
                return resolver
        return None

    def find_planned_match(self, url: str) -> HostMeta | None:
        from urllib.parse import urlparse

        try:
            host = (urlparse(url.strip()).hostname or "").lower()
        except ValueError:
            return None
        if not host:
            return None
        for meta in PLANNED_HOSTS:
            if any(host == domain or host.endswith("." + domain) for domain in meta.domains):
                return meta
        return None

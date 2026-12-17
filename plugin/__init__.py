"""User override of the bundled ``platforms/qqbot`` plugin.

Same plugin key (``platforms/qqbot``) so it shadows the bundled copy. ``register`` runs the
bundled registration unchanged (setup wizard, env bridge, authz, cron sender...) and only swaps
the adapter class for :class:`GroupAdminQQAdapter`, a subclass of the bundled ``QQAdapter``.
"""

from __future__ import annotations

from plugins.platforms.qqbot import register as _bundled_register

from .group_admin_adapter import GroupAdminQQAdapter, reset_idle_group_session


class _SwapAdapterContext:
    """Plugin context proxy: forwards everything, replaces ``adapter_factory`` for qqbot."""

    def __init__(self, ctx):
        self._ctx = ctx

    def register_platform(self, *args, **kwargs):
        if kwargs.get("name") != "qqbot" or "adapter_factory" not in kwargs:
            raise TypeError("bundled qqbot register() changed shape; refusing to guess the adapter slot")
        kwargs["adapter_factory"] = GroupAdminQQAdapter
        return self._ctx.register_platform(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._ctx, name)


def register(ctx) -> None:
    _bundled_register(_SwapAdapterContext(ctx))
    # issue #87: idle group sessions start over (session_idle_minutes in qq_group_admin.yaml)
    ctx.register_hook("pre_gateway_dispatch", reset_idle_group_session)

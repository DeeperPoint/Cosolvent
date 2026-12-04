"""FastAPI application factory."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.routing import APIRoute

from app.core.config import settings
from app.core.database import close_db, connect_db
from app.core.exceptions import register_exception_handlers
from app.core import live
from app.core.marketplace_config import (
    get_marketplace_config,
    load_marketplace_config,
    set_marketplace_config,
)
from app.core.middleware import register_middleware
from app.core.redis import close_redis, connect_redis

logger = logging.getLogger("cosolvent")


def _runtime_config_path() -> Path:
    requested = Path(settings.marketplace_config_path)
    return requested.resolve() if requested.is_absolute() else (Path.cwd() / requested).resolve()


def _example_config_path(runtime_path: Path) -> Path:
    if runtime_path.suffix.lower() in {".yaml", ".yml"}:
        return runtime_path.with_name(f"{runtime_path.stem}.example{runtime_path.suffix}")
    return runtime_path.with_name("marketplace.example.yaml")


def _load_startup_marketplace_config():
    runtime_path = _runtime_config_path()
    try:
        return load_marketplace_config(runtime_path)
    except FileNotFoundError:
        example_path = _example_config_path(runtime_path)
        if not example_path.exists():
            raise
        logger.warning(
            "Marketplace config missing at %s; falling back to example config at %s",
            runtime_path,
            example_path,
        )
        return load_marketplace_config(example_path)


def create_app() -> FastAPI:
    logging.basicConfig(
        level=logging.DEBUG if settings.debug else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    # Load marketplace config early — fail fast on bad config
    mc = _load_startup_marketplace_config()
    set_marketplace_config(mc)
    logger.info("Loaded marketplace config: %s", mc.marketplace.name)

    application = FastAPI(
        title=mc.marketplace.name,
        description=mc.marketplace.description,
        docs_url="/docs",
        openapi_url="/openapi.json",
    )

    register_exception_handlers(application)
    register_middleware(application)
    # Live "something changed" signals to each user's open tabs (see app/core/live.py).
    application.add_middleware(live.LiveSignalMiddleware)
    application.include_router(live.router)

    # ── lifecycle events ─────────────────────────────────────────
    @application.on_event("startup")
    async def on_startup() -> None:
        await connect_db()
        try:
            await connect_redis()
            logger.info("Database and Redis connected")
        except Exception:
            # Redis is optional for non-queue request paths; keep API available.
            logger.exception("Redis connection failed at startup; continuing without queue backend")

        # Migrate legacy AI settings to multi-provider schema
        try:
            from app.modules.ai.settings_migration import migrate_llm_settings
            await migrate_llm_settings()
        except Exception:
            logger.exception("AI settings migration failed; continuing with defaults")

        # Relay live signals from any process (API or worker) to this process's open tabs.
        application.state.live_listener = asyncio.create_task(live.listen_forever())

    @application.on_event("shutdown")
    async def on_shutdown() -> None:
        listener = getattr(application.state, "live_listener", None)
        if listener is not None:
            listener.cancel()
            try:
                await listener
            except (asyncio.CancelledError, Exception):
                pass
        await live.close()
        try:
            await close_redis()
        except Exception:
            logger.exception("Redis close failed during shutdown")
        finally:
            try:
                await close_db()
            except Exception:
                logger.exception("Database close failed during shutdown")
        logger.info("Connections closed")

    # ── health check ─────────────────────────────────────────────
    @application.get("/api/health")
    async def health():
        return {"status": "ok", "marketplace": mc.marketplace.name}

    # ── register routers (added in later phases) ─────────────────
    _register_routers(application)

    return application


def _register_routers(application: FastAPI) -> None:
    """Import and include module routers."""
    from app.modules.admin.router import router as admin_router
    from app.modules.ai.router import router as ai_router
    from app.modules.auth.router import router as auth_router
    from app.modules.communication.router import router as comms_router
    from app.modules.deals.router import router as deals_router
    from app.modules.discovery.router import router as discovery_router
    from app.modules.files.router import router as files_router
    from app.modules.knowledge.router import router as knowledge_router
    from app.modules.notifications.router import router as notif_router
    from app.modules.population.router import router as population_router
    from app.modules.profiles.router import router as profiles_router
    from app.modules.reputation.router import router as reputation_router
    from app.modules.setup.router import router as setup_router
    from app.modules.activity.router import router as activity_router
    from app.modules.showcase.router import router as showcase_router

    application.include_router(auth_router, prefix="/api/auth", tags=["auth"])
    application.include_router(profiles_router, prefix="/api/profiles", tags=["profiles"])
    application.include_router(files_router, prefix="/api/files", tags=["files"])
    application.include_router(comms_router, prefix="/api", tags=["communication"])
    application.include_router(deals_router, prefix="/api/deals", tags=["deals"])
    application.include_router(discovery_router, prefix="/api/search", tags=["discovery"])
    application.include_router(notif_router, prefix="/api/notifications", tags=["notifications"])
    application.include_router(ai_router, prefix="/api/ai", tags=["ai"])
    application.include_router(knowledge_router, prefix="/api/knowledge", tags=["knowledge"])
    application.include_router(reputation_router, prefix="/api/reputation", tags=["reputation"])
    application.include_router(admin_router, prefix="/api/admin", tags=["admin"])
    application.include_router(population_router, prefix="/api/admin/population", tags=["population"])
    application.include_router(showcase_router, prefix="/api/showcase", tags=["showcase"])
    application.include_router(activity_router, prefix="/api", tags=["activity"])
    application.include_router(setup_router, tags=["setup"])

    @application.get("/api/marketplace", tags=["marketplace"])
    async def get_marketplace_info() -> dict:
        """Public marketplace metadata — the participant-type taxonomy a demo-ui role
        picker (or a registration form) needs before the visitor is authenticated. Not
        a new information disclosure: the same taxonomy is already visible in /docs and
        the generated frontend's /register/{type} routes.

        ``stats`` is a deliberately narrow, aggregate-only slice (counts, no PII) —
        the same posture as a storefront's public "N members" counter — so a landing
        page can show real numbers instead of the hardcoded placeholder stats earlier
        demo-UI designs used."""
        from app.core.marketplace_config import get_marketplace_config
        from app.modules.analytics import repository as analytics_repo

        config = get_marketplace_config()
        by_type = await analytics_repo.profile_counts_by_type(status="active")
        deals = await analytics_repo.all_deals()
        stats = {
            "participant_count": sum(b["real"] + b["synthetic"] for b in by_type.values()),
            "active_deals": sum(1 for d in deals if d.get("status") not in ("closed", "cancelled")),
            "completed_deals": sum(1 for d in deals if d.get("status") == "handoff"),
        }
        return {
            "name": config.marketplace.name,
            "description": config.marketplace.description,
            "participant_types": [
                {"slug": pt.slug, "name": pt.name, "role": pt.role} for pt in config.participant_types
            ],
            "stats": stats,
        }

    @application.get("/api/mode", tags=["mode"])
    async def get_mode() -> dict:
        """Current Demo Mode staging + capabilities (Phase 6a / story-progression §11).

        ``synthetic_only`` is true in every demo mode: a frontend shows a "synthetic people
        only" banner and hides sign-up, uploads and own-words intake (core/demo_policy.py)."""
        from app.core import demo_policy
        from app.core.config import settings

        mode = settings.demo_mode
        return {
            "demo_mode": mode,
            "writable": mode in ("off", "live", "full"),
            "stateful_deal_lifecycle": mode in ("off", "full"),
            "live_ai": mode in ("off", "live", "full"),
            **demo_policy.capabilities(),
        }

    generated_alias_path = Path(__file__).parent / "generated" / "role_alias_router.py"
    if generated_alias_path.exists():
        mc = get_marketplace_config()
        stale = _stale_generated_roles(mc)
        if stale:
            # The aliases were compiled from a different marketplace than the one
            # this process loaded, which happens whenever MARKETPLACE_CONFIG_PATH
            # changes without a recompile — including two instances serving two
            # verticals from one checkout. Mounting them would advertise routes for
            # participant types this market does not have; they would refuse every
            # call anyway, having no type to match. The generic
            # /api/profiles/{type_slug} routes are driven by the loaded config and
            # serve this market correctly, so they stay visible instead.
            logger.warning(
                "Skipped generated role aliases: compiled for %s, but this marketplace (%s) "
                "defines %s. Re-run the compiler to regenerate them; the generic "
                "/api/profiles/{type_slug} routes serve this market in the meantime.",
                ", ".join(sorted(stale)),
                mc.marketplace.name,
                ", ".join(pt.slug for pt in mc.participant_types),
            )
        else:
            from app.generated.role_alias_router import router as generated_role_router

            application.include_router(generated_role_router)
            _hide_generic_profile_routes_from_docs(application)
            logger.info("Loaded generated role aliases from %s", generated_alias_path)


def _stale_generated_roles(mc) -> set[str]:
    """Compiled role slugs this marketplace has no participant type for.

    Read from the generated registry rather than by importing the alias router,
    because importing it is the thing being decided — its request models are built
    from the compiled enums, and those belong to whichever market was compiled.
    """
    try:
        from app.generated.role_registry import ROLE_SLUGS
    except Exception:  # a build without the registry: nothing to check against
        return set()
    return set(ROLE_SLUGS) - {pt.slug for pt in mc.participant_types}


def _hide_generic_profile_routes_from_docs(application: FastAPI) -> None:
    for route in application.routes:
        if isinstance(route, APIRoute) and route.path.startswith("/api/profiles/{type_slug}"):
            route.include_in_schema = False
    application.openapi_schema = None


app = create_app()

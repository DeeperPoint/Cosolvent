"""Twin provisioning: sequencing, preflight and stage selection.

The stages themselves are the same functions their standalone commands call and
are covered by those commands' tests. What is new here — and what these cover —
is the orchestration: what runs, in what order, what is refused before anything
writes, and where a run stops.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from cli import provision
from cli.provision import ProvisionPlan, StageResult

CONFIG = "tests/test_config/agriculture.yaml"


def _plan(**kw) -> ProvisionPlan:
    kw.setdefault("config_path", CONFIG)
    return ProvisionPlan(**kw)


# -- Stage selection ------------------------------------------------------

class TestStageSelection:
    def test_all_stages_run_by_default(self):
        plan = _plan()
        assert all(plan.runs(s) for s in provision.STAGES)

    def test_only_restricts_to_named_stages(self):
        plan = _plan(only=("population",))
        assert plan.runs("population")
        assert not plan.runs("precompute")
        assert not plan.runs("preflight")

    def test_skip_excludes_named_stages(self):
        plan = _plan(skip=("precompute",))
        assert plan.runs("population")
        assert not plan.runs("precompute")

    def test_only_takes_precedence_over_skip(self):
        """Both given is a contradiction; --only is the more explicit instruction."""
        plan = _plan(only=("knowledge",), skip=("knowledge",))
        assert plan.runs("knowledge")

    def test_only_does_not_narrow_what_preflight_validates(self):
        """`--only preflight` is how an operator asks "would a full run succeed?".
        Gating the checks on execution scope made it validate *less* than a real
        run - the exact opposite of its purpose."""
        plan = _plan(only=("preflight",), population="p.json")
        assert not plan.runs("population")      # will not execute
        assert plan.validates("population")     # but is still checked

    def test_skip_does_narrow_what_preflight_validates(self):
        """Skipping a stage is a statement that its preconditions do not apply."""
        plan = _plan(skip=("population",), population="p.json")
        assert not plan.validates("population")

    def test_dry_run_describes_without_executing(self):
        lines = provision.describe_plan(_plan(population="p.json"))
        assert lines[0].startswith("would run: preflight -> configure")
        # Stages with no input are called out rather than silently no-oping.
        assert any("knowledge" in line and "skipped" in line for line in lines)


# -- Preflight ------------------------------------------------------------

class TestPreflight:
    async def test_rejects_an_unparseable_config(self):
        res = await provision.preflight(ProvisionPlan(config_path="does/not/exist.yaml"))
        assert res.status == "failed"
        assert "marketplace config" in res.detail

    async def test_rejects_a_missing_input_file(self):
        plan = _plan(population="no/such/population.json", index=False)
        res = await provision.preflight(plan)
        assert res.status == "failed"
        assert "population file not found" in res.detail

    async def test_rejects_a_placeholder_watermark_secret(self, monkeypatch, tmp_path):
        """A placeholder secret rejects every record at the boundary — catching it
        here costs milliseconds instead of a full load that admits nothing."""
        from app.core.config import settings

        pop = tmp_path / "population.json"
        pop.write_text("[]", encoding="utf-8")
        monkeypatch.setattr(settings, "synthetic_watermark_secret", "change-me-synthetic")

        res = await provision.preflight(_plan(population=str(pop), index=False))
        assert res.status == "failed"
        assert "WATERMARK_SECRET" in res.detail

    async def test_accepts_a_real_watermark_secret(self, monkeypatch, tmp_path):
        from app.core.config import settings

        pop = tmp_path / "population.json"
        pop.write_text("[]", encoding="utf-8")
        monkeypatch.setattr(settings, "synthetic_watermark_secret", "a-real-secret")
        monkeypatch.setattr(settings, "demo_mode", "showcase")  # a demo population needs a demo deployment

        res = await provision.preflight(_plan(population=str(pop), index=False))
        assert res.status == "ok"

    async def test_reports_the_marketplace_it_resolved(self):
        res = await provision.preflight(_plan(index=False, skip=("precompute",)))
        assert res.status == "ok"
        assert "GrainPlaza" in res.detail

    async def test_embedding_check_runs_when_indexing(self, monkeypatch, tmp_path):
        from app.core.config import settings

        pop = tmp_path / "population.json"
        pop.write_text("[]", encoding="utf-8")
        monkeypatch.setattr(settings, "synthetic_watermark_secret", "a-real-secret")

        with patch.object(
            provision, "check_embedding_provider",
            new=AsyncMock(return_value=(False, "no API key")),
        ):
            res = await provision.preflight(_plan(population=str(pop), index=True))
        assert res.status == "failed"
        assert "no API key" in res.detail

    async def test_embedding_check_skipped_when_not_indexing(self, monkeypatch, tmp_path):
        from app.core.config import settings

        pop = tmp_path / "population.json"
        pop.write_text("[]", encoding="utf-8")
        monkeypatch.setattr(settings, "synthetic_watermark_secret", "a-real-secret")
        monkeypatch.setattr(settings, "demo_mode", "showcase")

        called = AsyncMock(return_value=(False, "should not be consulted"))
        with patch.object(provision, "check_embedding_provider", new=called):
            res = await provision.preflight(
                _plan(population=str(pop), index=False, skip=("precompute",))
            )
        assert res.status == "ok"
        called.assert_not_awaited()


class TestPreflightWithAGeneratedConfig:
    """`--domain-schema` makes `configure` write the config file, so preflight
    cannot demand that it already exists - that combination could never run."""

    async def test_a_config_that_configure_will_generate_need_not_exist_yet(self, tmp_path):
        schema = tmp_path / "grain_schema.yaml"
        schema.write_text("domain: grain_trade", encoding="utf-8")
        plan = _plan(config_path=str(tmp_path / "does-not-exist.yaml"),
                     domain_schema=str(schema), skip=("population", "precompute"))

        result = await provision.preflight(plan)

        assert result.status == "ok"
        assert "to be generated from" in result.detail

    async def test_a_missing_config_directory_is_still_refused(self, tmp_path):
        schema = tmp_path / "grain_schema.yaml"
        schema.write_text("domain: grain_trade", encoding="utf-8")
        plan = _plan(config_path=str(tmp_path / "nope" / "marketplace.yaml"),
                     domain_schema=str(schema), skip=("population", "precompute"))

        result = await provision.preflight(plan)

        assert result.status == "failed"
        assert "config directory not found" in result.detail

    async def test_skipping_configure_brings_the_config_requirement_back(self, tmp_path):
        """`--skip configure` says nothing will generate it, so it must be there."""
        schema = tmp_path / "grain_schema.yaml"
        schema.write_text("domain: grain_trade", encoding="utf-8")
        plan = _plan(config_path=str(tmp_path / "does-not-exist.yaml"),
                     domain_schema=str(schema),
                     skip=("configure", "population", "precompute"))

        result = await provision.preflight(plan)

        assert result.status == "failed"
        assert "marketplace config" in result.detail


class TestEmbeddingProviderCheck:
    async def test_rejects_an_unkeyed_provider(self, monkeypatch):
        """The failure this command exists to prevent: records load, nothing indexes."""
        from app.core.config import settings

        monkeypatch.setattr(settings, "openai_api_key", "", raising=False)
        with patch(
            "app.modules.ai.repository.get_embedding_config",
            new=AsyncMock(return_value={"provider": "openai", "model": "m", "dimensions": 1536}),
        ):
            ok, detail = await provision.check_embedding_provider()
        assert ok is False
        assert "no API key" in detail

    async def test_rejects_a_dimension_mismatch(self, monkeypatch):
        from app.core.config import settings

        monkeypatch.setattr(settings, "gemini_api_key", "key", raising=False)
        with patch(
            "app.modules.ai.repository.get_embedding_config",
            new=AsyncMock(return_value={"provider": "gemini", "model": "m", "dimensions": 768}),
        ):
            ok, detail = await provision.check_embedding_provider()
        assert ok is False
        assert "768" in detail

    async def test_accepts_a_keyed_compatible_provider(self, monkeypatch):
        from app.core.config import settings

        monkeypatch.setattr(settings, "openrouter_api_key", "key", raising=False)
        with patch(
            "app.modules.ai.repository.get_embedding_config",
            new=AsyncMock(return_value={"provider": "openrouter", "model": "m", "dimensions": 1536}),
        ):
            ok, detail = await provision.check_embedding_provider()
        assert ok is True
        assert "openrouter" in detail

    async def test_rejects_an_unregistered_provider(self):
        with patch(
            "app.modules.ai.repository.get_embedding_config",
            new=AsyncMock(return_value={"provider": "nonesuch", "model": "m", "dimensions": 1536}),
        ):
            ok, detail = await provision.check_embedding_provider()
        assert ok is False
        assert "registry" in detail


# -- Stages that are skipped without input --------------------------------

class TestSkippedStages:
    async def test_knowledge_skipped_without_references(self):
        res = await provision.knowledge(_plan())
        assert res.status == "skipped"

    async def test_population_skipped_without_a_file(self):
        res = await provision.population(_plan())
        assert res.status == "skipped"

    def test_contract_skipped_without_a_schema_dir(self):
        res = provision.contract(_plan())
        assert res.status == "skipped"


# -- Precompute guard -----------------------------------------------------

class TestPrecomputeGuard:
    async def test_refuses_to_cache_a_partial_market(self):
        """A cache built over a partially loaded population presents as deliberate
        rather than broken, which is worse than an obvious failure."""
        pop = StageResult("population", "ok", "", {"loaded": 4, "rejected": 2})
        res = await provision.precompute(_plan(), pop)
        assert res.status == "failed"
        assert "--allow-partial" in res.detail

    async def test_refuses_when_records_loaded_but_did_not_index(self):
        """Observed live: a transient provider error left 1 of 6 records unindexed.
        Those records are in the database and invisible to search, so a cache built
        over them presents a market missing a participant."""
        pop = StageResult("population", "ok", "", {"loaded": 6, "rejected": 0, "unindexed": 1})
        res = await provision.precompute(_plan(), pop)
        assert res.status == "failed"
        assert "not indexed" in res.detail

    async def test_reports_both_kinds_of_incompleteness(self):
        pop = StageResult("population", "ok", "", {"loaded": 4, "rejected": 2, "unindexed": 1})
        res = await provision.precompute(_plan(), pop)
        assert res.status == "failed"
        assert "2 rejected" in res.detail and "1 loaded but not indexed" in res.detail

    async def test_allow_partial_overrides_the_guard(self):
        pop = StageResult("population", "ok", "", {"loaded": 4, "rejected": 2})
        with patch(
            "app.modules.showcase.run_precompute",
            new=AsyncMock(return_value=type("R", (), {
                "personas_cached": 4, "matches_cached": 2, "qa_cached": 1, "errors": [],
            })()),
        ):
            res = await provision.precompute(_plan(allow_partial=True), pop)
        assert res.status == "ok"

    async def test_runs_when_nothing_was_rejected(self):
        pop = StageResult("population", "ok", "", {"loaded": 6, "rejected": 0})
        with patch(
            "app.modules.showcase.run_precompute",
            new=AsyncMock(return_value=type("R", (), {
                "personas_cached": 6, "matches_cached": 3, "qa_cached": 2, "errors": [],
            })()),
        ):
            res = await provision.precompute(_plan(), pop)
        assert res.status == "ok"
        assert res.data["personas"] == 6


# -- Sequencing -----------------------------------------------------------

class TestSequencing:
    async def test_stops_at_the_first_failure(self, monkeypatch):
        """A stage that fails must not be followed by one that assumes it worked."""
        monkeypatch.setattr(provision, "preflight", AsyncMock(
            return_value=StageResult("preflight", "ok", "")))
        monkeypatch.setattr(provision, "configure", lambda plan: StageResult(
            "configure", "failed", "boom"))
        should_not_run = AsyncMock()
        monkeypatch.setattr(provision, "knowledge", should_not_run)

        with patch("app.core.database.connect_db", new=AsyncMock()), \
             patch("app.core.database.close_db", new=AsyncMock()):
            results = await provision.run_stages(_plan())

        assert [r.name for r in results] == ["preflight", "configure"]
        should_not_run.assert_not_awaited()

    async def test_a_failed_preflight_writes_nothing(self, monkeypatch):
        monkeypatch.setattr(provision, "preflight", AsyncMock(
            return_value=StageResult("preflight", "failed", "bad config")))
        never = AsyncMock()
        monkeypatch.setattr(provision, "knowledge", never)

        with patch("app.core.database.connect_db", new=AsyncMock()), \
             patch("app.core.database.close_db", new=AsyncMock()):
            results = await provision.run_stages(_plan())

        assert len(results) == 1 and results[0].status == "failed"
        never.assert_not_awaited()

    async def test_unreachable_database_is_reported_as_preflight(self):
        with patch("app.core.database.connect_db", new=AsyncMock(side_effect=OSError("refused"))):
            results = await provision.run_stages(_plan())
        assert len(results) == 1
        assert results[0].name == "preflight" and results[0].status == "failed"
        assert "database unreachable" in results[0].detail

    async def test_stages_run_in_the_declared_order(self, monkeypatch):
        """Ordering is load-bearing: contract before population, population before precompute."""
        seen: list[str] = []

        monkeypatch.setattr(provision, "preflight", AsyncMock(
            return_value=StageResult("preflight", "ok", "")))
        monkeypatch.setattr(provision, "configure",
                            lambda p: (seen.append("configure"), StageResult("configure", "ok"))[1])
        for name in ("knowledge", "population"):
            monkeypatch.setattr(
                provision, name,
                AsyncMock(side_effect=lambda p, n=name: (seen.append(n), StageResult(n, "ok"))[1]),
            )
        monkeypatch.setattr(provision, "contract",
                            lambda p: (seen.append("contract"), StageResult("contract", "ok"))[1])
        monkeypatch.setattr(
            provision, "precompute",
            AsyncMock(side_effect=lambda p, pop: (seen.append("precompute"), StageResult("precompute", "ok"))[1]),
        )

        with patch("app.core.database.connect_db", new=AsyncMock()), \
             patch("app.core.database.close_db", new=AsyncMock()):
            await provision.run_stages(_plan())

        assert seen == ["configure", "knowledge", "contract", "population", "precompute"]

    async def test_a_raising_stage_is_reported_not_propagated(self, monkeypatch):
        """An operator needs to know which step broke and that nothing after it
        ran. A stack trace buries both, so the exception becomes a failed stage."""
        monkeypatch.setattr(provision, "preflight", AsyncMock(
            return_value=StageResult("preflight", "ok", "")))
        monkeypatch.setattr(provision, "configure",
                            lambda p: (_ for _ in ()).throw(RuntimeError("kaboom")))
        never = AsyncMock()
        monkeypatch.setattr(provision, "knowledge", never)
        closed = AsyncMock()

        with patch("app.core.database.connect_db", new=AsyncMock()), \
             patch("app.core.database.close_db", new=closed):
            results = await provision.run_stages(_plan())

        assert [r.name for r in results] == ["preflight", "configure"]
        assert results[-1].status == "failed"
        assert "RuntimeError: kaboom" in results[-1].detail
        never.assert_not_awaited()
        # The connection is still released on the failure path.
        closed.assert_awaited()


# ── the demo bootstrap stages: admin, routes, and the deployment-mode check ──

class TestDemoBootstrapStages:
    async def test_population_mode_must_match_the_deployment(self, monkeypatch, tmp_path):
        from app.core.config import settings

        pop = tmp_path / "population.json"
        pop.write_text("[]", encoding="utf-8")
        monkeypatch.setattr(settings, "synthetic_watermark_secret", "a-real-secret")
        monkeypatch.setattr(settings, "demo_mode", "off")
        res = await provision.preflight(_plan(population=str(pop), index=False, mode="demo"))
        assert res.status == "failed" and "DEMO_MODE=off" in res.detail

        monkeypatch.setattr(settings, "demo_mode", "live")
        res = await provision.preflight(_plan(population=str(pop), index=False, mode="production"))
        assert res.status == "failed" and "mode=demo" in res.detail

    async def test_admin_needs_a_password_from_the_environment(self, monkeypatch):
        monkeypatch.delenv(provision.ADMIN_PASSWORD_ENV, raising=False)
        res = await provision.preflight(_plan(index=False, skip=("precompute",), admin_email="a@example.com"))
        assert res.status == "failed" and provision.ADMIN_PASSWORD_ENV in res.detail

    async def test_admin_stage_creates_once_and_then_skips(self, monkeypatch):
        from app.core.exceptions import ConflictError

        monkeypatch.setenv(provision.ADMIN_PASSWORD_ENV, "a-long-password")
        create = AsyncMock(side_effect=[{"user_id": "a1"}, ConflictError("Admin already exists")])
        with patch("app.modules.auth.service.bootstrap_admin", new=create):
            first = await provision.admin(_plan(admin_email=" Admin@Example.com "))
            second = await provision.admin(_plan(admin_email="admin@example.com"))
        assert first.status == "ok" and second.status == "skipped"
        create.assert_any_await("admin@example.com", "a-long-password")

    async def test_routes_load_from_a_directory_once_each(self, tmp_path):
        import json

        route = {"gate_name": "certified", "condition": {"field": "country", "op": "equals", "value": "Canada"},
                 "rationale": "Equivalent certificate", "granting_authority": "Reg 1, s.2",
                 "evidence_status": "confirmed", "requires": ["Show the certificate"]}
        (tmp_path / "01.json").write_text(json.dumps(route))
        (tmp_path / "02.json").write_text(json.dumps({**route, "rationale": "Another way"}))
        cfg = tmp_path / "m.yaml"
        import yaml

        raw = yaml.safe_load(open(CONFIG).read())
        raw["discovery"]["matching"] = {"per_target": {"producer": {"vector_weight": 1.0, "hard_gates": [
            {"name": "certified", "field": "country", "op": "equals", "value": "Canada"}]}}}
        cfg.write_text(yaml.safe_dump(raw))

        create = AsyncMock(return_value="h1")
        existing = [{"gate_name": "certified", "rationale": "Another way"}]
        with patch("app.modules.knowledge.create_escape_hatch", new=create), \
             patch("app.modules.knowledge.list_escape_hatches", new=AsyncMock(return_value=existing)):
            res = await provision.routes(ProvisionPlan(config_path=str(cfg), routes=str(tmp_path)))

        assert res.status == "ok" and res.data == {"created": ["01.json"], "already_there": 1}
        kwargs = create.await_args.kwargs
        assert kwargs["evidence_status"] == "confirmed" and kwargs["metadata"] == {"requires": ["Show the certificate"]}

    async def test_a_route_for_an_unknown_rule_fails_the_stage(self, tmp_path):
        import json

        (tmp_path / "r.json").write_text(json.dumps({"gate_name": "nope", "condition": {"field": "country"}}))
        with patch("app.modules.knowledge.list_escape_hatches", new=AsyncMock(return_value=[])):
            res = await provision.routes(_plan(routes=str(tmp_path)))
        assert res.status == "failed" and "nope" in res.detail

    def test_routes_run_after_the_population_and_before_the_showcase(self):
        order = provision.RUN_ORDER
        assert order.index("admin") < order.index("population") < order.index("routes") < order.index("precompute")

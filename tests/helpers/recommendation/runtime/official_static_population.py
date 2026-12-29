from datetime import date

from tests.helpers.recommendation.market_data import (
    FEATURE_WEIGHT_POLICY,
    LONG_POLICY,
    MARKET_REGIME_POLICY,
    NEWS_POLICY,
    NOW,
    TAIL_POLICY,
    BuildHistoryBars,
    BuildHistoryPriceBasis,
    BuildMarketQuote,
    BuildMarketService,
    CountingHistoryClient,
    FeatureBuilder,
    StaticGateway,
)
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.domain.security_master import ListedSecurity
from trader.recommendation.infra.market_data.published_references import PublishedReferences


def BuildOfficialPopulation():
    return (
        ListedSecurity("300001", "证券300001", "chinext", date(2020, 1, 2), None, "fixture"),
        ListedSecurity("600001", "证券600001", "main", date(2020, 1, 2), None, "fixture"),
    )


def BuildReferenceReader(state):
    return PublishedReferences(
        lambda: state["reference"],
        lambda: state["reference"].identity if state["reference"] else None,
        lambda _: (),
        max_age_seconds=86400,
    )


def BuildStaticPopulationFixture(*, quotes=None, missing=False, population=None, **options):
    state = {"reference": None if missing else PreparedFixture(NOW, population or BuildOfficialPopulation())}
    gateway = StaticGateway((BuildMarketQuote(),) if quotes is None else quotes)
    history = CountingHistoryClient(BuildHistoryBars(), price_anchors=BuildHistoryPriceBasis(10.59, 10.59).anchors)
    service = BuildMarketService(
        gateway,
        history,
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        published_references=options.pop("published_references", BuildReferenceReader(state)),
        **options,
    )
    return state, gateway, history, service

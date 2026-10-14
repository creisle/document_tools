from typing import Any, Literal, TypedDict

from psycopg import Connection


class ArticleMetadataInput(TypedDict):
    pmid: str
    doi: str | None
    journal: str | None
    pmcid: str | None
    pubdate: str | None
    pubtype: str | None
    title: str | None


class ArticleMetadata(ArticleMetadataInput):
    id: int
    last_updated_at: str


class PubMedAbstractInput(TypedDict):
    pmid: str
    xml: str
    md: str | None
    text: str | None


class PubMedAbstract(PubMedAbstractInput):
    id: int
    last_updated_at: str


class PubMedAbstractWithMetadata(ArticleMetadataInput, PubMedAbstract):
    pass


class CrossrefAbstractInput(TypedDict):
    doi: str
    xml: str | None
    md: str | None
    text: str | None
    title: str | None
    journal: str | None
    pubdate: str | None
    pubtype: str | None
    json_data: str


class CrossrefAbstract(CrossrefAbstractInput):
    id: int
    last_updated_at: str


class TrialDocumentRow(TypedDict):
    id: int
    nct_id: str
    trial_version: str
    text: str
    json_data: dict | None
    last_updated_at: str
    overall_status: str | None
    sex: Literal["ALL", "FEMALE", "MALE"] | None
    age: Literal["ADULT", "PEDIATRIC"] | None
    intervention_type: str | None


class PMCDocumentInput(TypedDict):
    pmcid: str
    version: str | None
    is_historical_ocr: bool
    is_manuscript: bool
    is_pmc_openaccess: bool
    license_code: str | None
    xml: str
    md: str | None
    text: str | None


class PMCDocument(PMCDocumentInput):
    id: int
    last_updated_at: str


class AwsObjectCacheInput(TypedDict):
    bucket: str
    key: str
    response: str


class AwsObjectCacheRow(AwsObjectCacheInput):
    id: int
    last_updated_at: str


DbConnection = Connection[dict[str, Any]]

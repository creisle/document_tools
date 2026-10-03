import os
import xml.etree.ElementTree as ET
from io import BytesIO, StringIO
from typing import Literal
from urllib.parse import parse_qs, urlparse

import bioc
import requests
import requests_cache
from bioconverters.pmcxml import pmcxml2bioc
from bioconverters.pubmedxml import pubmedxml2bioc
from requests_cache.models.response import BaseResponse
from requests_ratelimiter import LimiterAdapter

from ..config import CACHE_CONFIG, CACHE_DATA_DIR, CACHE_DIR, CacheConfig
from urllib3.response import HTTPResponse
from urllib3.util import Retry

CACHE_FILE = str(CACHE_DIR / "requests_cache.sqlite")
EFETCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
ESUMMARY_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
LITVAR_URL = "https://www.ncbi.nlm.nih.gov/research/litvar2-api"
ONE_DAY = 60 * 60 * 24
BASE_DATA_FOLDER = str(CACHE_DATA_DIR)


def setup_cached_session(
    cache_name: str,
    per_second=2,
    backoff_factor=5,
    cache_config: CacheConfig = CACHE_CONFIG,
    **kwargs,
):
    """Create a cached session with SQLite by default or Redis when configured."""

    if "backend" not in kwargs:
        if cache_config.redis_url:
            try:
                from redis import Redis
            except ImportError as err:
                raise ImportError(
                    "Redis caching requires the 'redis' package"
                ) from err

            kwargs["backend"] = "redis"
            kwargs["cache_name"] = cache_config.redis_namespace
            kwargs["connection"] = Redis.from_url(cache_config.redis_url)
        else:
            kwargs["backend"] = "sqlite"
            kwargs["cache_name"] = cache_name
    else:
        kwargs.setdefault("cache_name", cache_name)

    session = requests_cache.CachedSession(**kwargs)
    retry = Retry(
        total=5,
        connect=3,
        read=3,
        status=5,
        backoff_factor=backoff_factor,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=frozenset(["GET", "POST", "HEAD", "OPTIONS"]),
        raise_on_status=False,
    )

    session.mount(
        "https://",
        LimiterAdapter(
            per_second=per_second,
            per_host=True,
            max_retries=retry,
        ),
    )
    return session


DEFAULT_SESSION = setup_cached_session(
    cache_name=CACHE_FILE,
    urls_expire_after={
        "https://eutils.ncbi.nlm.nih.gov/*": requests_cache.NEVER_EXPIRE,
        "https://www.ncbi.nlm.nih.gov/research/bionlp/RESTful/pmcoa.cgi/BioC_xml*": requests_cache.NEVER_EXPIRE,
        "https://www.ncbi.nlm.nih.gov/pmc/utils/oa*": requests_cache.NEVER_EXPIRE,
        "https://ftp.ncbi.nlm.nih.gov/*": requests_cache.NEVER_EXPIRE,
        "https://api.elsevier.com/*": requests_cache.NEVER_EXPIRE,
        f"{LITVAR_URL}/*": ONE_DAY,
    },
    cache_control=False,
    cacheable_methods=["GET", "POST", "HEAD"],
    allowable_codes=(200, 404),
    ignored_parameters=None,  # ignores the PMCIDs otherwise for stupid reasons # type: ignore
    match_headers=False,
)

if "NCBI_API_KEY" in os.environ:
    DEFAULT_SESSION.headers.update({"api-key": os.environ["NCBI_API_KEY"]})


def split_articles_from_pubmed_xml(xml) -> dict[str, str]:
    # NCBI PMC returns articles inside an <article-set> root or as direct children
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        print(xml)
        raise
    articles = list(root.findall(".//PubmedArticle")) + list(
        root.findall(".//PubmedBookArticle")
    )
    result: dict[str, str] = {}
    for article in articles:
        # Convert the Element object back into a valid XML string
        xml_string = ET.tostring(article, encoding="unicode")
        article_id = article.find(".//PMID")
        assert article_id is not None
        assert article_id.text
        article_id = article_id.text.strip()
        assert article_id
        result[article_id] = xml_string
    return result


def split_xml_article_sets(resp):
    """
    Given a batch XML request, split the article-set into separate XML
    """
    parsed = urlparse(resp.request.url)
    query_params: dict = parse_qs(parsed.query)  # pyright: ignore[reportArgumentType]
    if "retmode" in query_params:
        assert query_params["retmode"][0] == "xml"

    return split_articles_from_pubmed_xml(resp.content)


def mock_cache_from_article_set_resp(resp: BaseResponse, session=DEFAULT_SESSION):
    """
    Given a batch XML request, split the article-set into separate XML and manually set the cache so that
    if that url for an individual article is made later it is already cached
    """

    parsed = urlparse(resp.request.url)
    query_params: dict = parse_qs(parsed.query)  # pyright: ignore[reportArgumentType]

    if "retmode" in query_params:
        assert query_params["retmode"][0] == "xml"
    base_url = parsed._replace(query="", fragment="").geturl()

    # NCBI PMC returns articles inside an <article-set> root or as direct children
    articles = split_xml_article_sets(resp)
    for article_id, xml_string in articles.items():
        # Construct the individual endpoint URL you plan to hit in the future

        req = requests.Request(
            "GET",
            base_url,
            params={"db": query_params["db"], "id": article_id, "retmode": "xml"},
        )

        prepared_request = req.prepare()
        # Create a mock HTTP response object using requests-cache internal tools
        mock_response = requests.Response()
        mock_response.url = req.url  # pyright: ignore[reportAttributeAccessIssue]
        mock_response.status_code = 200
        mock_response._content = xml_string.encode("utf-8")  # Cache saves raw bytes
        mock_response.request = prepared_request
        # FIX: Build a mock raw stream wrapper so requests-cache doesn't crash on NoneType
        mock_response.raw = HTTPResponse(
            body=BytesIO(mock_response._content),
            preload_content=False,
            request_url=prepared_request.url,  # Injects the expected attribute
        )

        # Manually save this response directly into the cache database
        session.cache.save_response(mock_response)


def convert_xml_to_bioc(xml: str, xml_source: Literal["pubmed", "pmc"]):
    col = bioc.BioCCollection()
    if xml_source.startswith("pmc"):
        for doc in pmcxml2bioc(
            StringIO(xml),
            all_xml_path_infon=False,
            mark_citations=False,
            trim_sentences=False,
            normalize_tables=False,
        ):
            col.add_document(doc)  # type: ignore
    elif xml_source == "pubmed":
        for doc in pubmedxml2bioc(StringIO(xml), trim_sentences=False):
            col.add_document(doc)
    else:
        raise NotImplementedError(
            f"unable to convert to bioc for source type ({xml_source})"
        )
    if len(col.documents) == 0:
        raise ValueError(f"no documents were converted from XML to bioc: {xml[:200]!r}")
    return bioc.dumps(col)


def get_plaintext_abstract_from_bioc(bioc_xml: str, source="pubmed") -> str | None:
    doc = bioc.loads(bioc_xml).documents

    if doc is None or len(doc) < 1:
        return None
    doc = doc[0]
    section_names = {p.infons["section"] for p in doc.passages}
    if source != "pubmed":
        assert "abstract" in section_names, (
            f'failed to find "abstract" in section names: {section_names}'
        )
        abstract_passage_index = max(
            [i for i, p in enumerate(doc.passages) if p.infons["section"] == "abstract"]
        )

        text = "".join([p.text for p in doc.passages[: abstract_passage_index + 1]])  # type: ignore
    else:
        text = "".join([p.text for p in doc.passages])  # type: ignore
    return text


def check_abstract_only(xml: str):
    """
    Check if an PMC XML file contains only a title ans abstract

    Args:
        xml: the xml string to be checked
    Returns:
        True: the XML is only the title/abstract
        False: other sections are present
    """

    sections = set()
    for doc in list(
        pmcxml2bioc(
            StringIO(xml),
            all_xml_path_infon=False,
            mark_citations=False,
            trim_sentences=False,
            normalize_tables=False,
        )
    ):
        for passage in doc.passages:  # type: ignore
            sections.add(passage.infons["section"])
    return not sections - {"title", "abstract"}
